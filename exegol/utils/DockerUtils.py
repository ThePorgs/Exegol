import os
from datetime import datetime
from time import sleep
from typing import List, Optional, Union, cast, Tuple, Set, Dict, Any

import docker
import requests.exceptions
from docker import DockerClient
from docker.errors import APIError, DockerException, NotFound, ImageNotFound
from docker.models.containers import Container
from docker.models.images import Image
from docker.models.networks import Network
from docker.models.volumes import Volume
from docker.types import IPAMPool, IPAMConfig
from requests import ReadTimeout

from exegol.config.ConstantConfig import ConstantConfig
from exegol.config.DataCache import DataCache
from exegol.config.EnvInfo import EnvInfo
from exegol.config.OptionResolver import OptionKey, OptionResolver
from exegol.console.ExegolStatus import ExegolStatus
from exegol.console.TUI import ExegolTUI
from exegol.exceptions.ExegolExceptions import ObjectNotFound
from exegol.manager.TaskManager import TaskManager
from exegol.model.ExegolContainer import ExegolContainer
from exegol.model.ExegolContainerTemplate import ExegolContainerTemplate
from exegol.model.ExegolImage import ExegolImage
from exegol.model.ExegolNetwork import ExegolNetwork
from exegol.model.SupabaseModels import SupabaseImage
from exegol.utils.ExeLog import logger, ExeLog
from exegol.utils.MetaSingleton import MetaSingleton
from exegol.utils.NetworkUtils import NetworkUtils
from exegol.utils.SessionHandler import SessionHandler
from exegol.utils.SupabaseUtils import SupabaseUtils


# SDK Documentation : https://docker-py.readthedocs.io/en/stable/index.html


def _docker_client_environment() -> Dict[str, str]:
    """Return the environment used to configure the docker client, with the docker settings resolved from the host user"""
    return EnvInfo.get_env_overlay(EnvInfo.docker_env_names)


def _podman_socket_candidates() -> List[str]:
    """Return the podman API sockets that can be used when no docker daemon is reachable.
    Podman serves a Docker compatible API on these sockets (systemctl [--user] enable --now podman.socket)."""
    candidates = []
    container_host = EnvInfo.get_env("CONTAINER_HOST")
    if container_host and container_host.startswith("unix://"):
        candidates.append(container_host)
    runtime_dir = EnvInfo.get_env("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidates.append(f"unix://{runtime_dir}/podman/podman.sock")
    candidates.append("unix:///run/podman/podman.sock")
    return [c for c in dict.fromkeys(candidates) if os.path.exists(c[len("unix://"):])]


class DockerUtils(metaclass=MetaSingleton):

    def __init__(self) -> None:
        """Utility class between exegol and the Docker SDK"""
        try:
            # Connect Docker SDK to the local docker instance.
            # Docker connection setting is loaded from the user environment variables.
            self.__client: DockerClient = self.__connect()
            # Check if the docker daemon is serving linux container
            self.__daemon_info = self.__client.info()
            if self.__daemon_info.get("OSType", "linux").lower() != "linux":
                logger.critical(
                    f"Docker daemon is not serving linux container ! Docker OS Type is: {self.__daemon_info.get('OSType', 'linux')}")
            EnvInfo.initData(self.__daemon_info, is_podman=self.__isPodman())
        except DockerException as err:
            if 'ConnectionRefusedError' in str(err):
                logger.critical(f"Unable to connect to docker (from env config). Is docker running on your machine? Exiting.{os.linesep}"
                                f"    Check documentation for help: https://docs.exegol.com/troubleshooting#unable-to-connect-to-docker")
            elif 'FileNotFoundError' in str(err):
                logger.critical(f"Unable to connect to docker. Is docker installed on your machine? Exiting.{os.linesep}"
                                f"    Check documentation for help: https://docs.exegol.com/troubleshooting#unable-to-connect-to-docker")
            elif 'PermissionError' in str(err):
                logger.critical(f"Docker is installed on your host but you don't have the permission to interact with it. Exiting.{os.linesep}"
                                f"    Check documentation for help: https://docs.exegol.com/first-install#_2-wrapper-install")
            else:
                logger.error(err)
                logger.critical(
                    "Unable to connect to docker (from env config). Is docker operational and accessible? on your machine? "
                    "Exiting.")
        except (ReadTimeout, requests.exceptions.ConnectionError):
            logger.critical("Docker daemon seems busy, Exegol receives timeout response. Try again later.")
        self.__images: Optional[List[ExegolImage]] = None
        self.__containers: Optional[List[ExegolContainer]] = None
        self.__containers_with_size: bool = False
        self.__docker_df_cache: Optional[Dict[str, Any]] = None

    @staticmethod
    def __connect() -> DockerClient:
        """Connect the Docker SDK to the local docker instance.
        Docker connection setting is loaded from the user environment variables.
        When nothing is configured and no docker daemon answers, fall back to a podman API socket if one is available."""
        environment = _docker_client_environment()
        try:
            return docker.from_env(environment=environment, timeout=300)
        except DockerException as err:
            if environment.get("DOCKER_HOST"):
                # The user explicitly configured a daemon, don't try to guess another one
                raise
            for socket in _podman_socket_candidates():
                logger.debug(f"Docker is not reachable ({err}), trying podman socket: {socket}")
                try:
                    client = DockerClient(base_url=socket, timeout=300)
                    client.ping()
                except (DockerException, requests.exceptions.ConnectionError) as podman_err:
                    logger.debug(f"Podman socket {socket} is not usable: {podman_err}")
                    continue
                # Shell sessions (docker / podman exec) must reach the same daemon as the SDK
                EnvInfo.setDockerHost(socket)
                return client
            raise

    def __isPodman(self) -> bool:
        """Check if the daemon behind the docker API is podman"""
        try:
            components = self.__client.version().get("Components") or []
        except (APIError, ReadTimeout, requests.exceptions.ConnectionError):
            return False
        return any("podman" in str(component.get("Name", "")).lower() for component in components)

    def clearCache(self) -> None:
        """Remove class's images and containers data cache
        Only needed if the list has to be updated in the same runtime at a later moment"""
        self.__containers = None
        self.__images = None
        self.__docker_df_cache = None

    def getDockerInfo(self) -> dict:
        """Fetch info from docker daemon"""
        return self.__daemon_info

    # # # Container Section # # #

    # Maximum time (in seconds) given to docker to compute the containers size before falling back to a listing without size
    # In advanced mode, the default client timeout is used instead
    __CONTAINER_SIZE_TIMEOUT = 60

    def __list_api_container(self, name: str, sparse: bool = False, with_size: bool = False) -> List[Container]:
        """List Exegol docker containers matching a name.
        Computing the containers size (with_size) can be very slow with heavy containers,
        this request is bounded by a timeout (the default one in advanced mode) and fallback to a listing without size."""
        filters = {"name": name, "label": f"{ExegolImage.Labels.app.value}=Exegol"}
        docker_containers = None
        try:
            if with_size:
                advanced_mode = logger.isEnabledFor(ExeLog.ADVANCED)
                default_timeout = self.__client.api.timeout
                # Do not change default timeout on advanced mode
                if not advanced_mode:
                    self.__client.api.timeout = self.__CONTAINER_SIZE_TIMEOUT
                try:
                    docker_containers = self.__client.api.containers(all=True, size=True, filters=filters)
                except ReadTimeout:
                    logger.warning("Docker took too long to compute the containers size, the container storage size will not be available."
                                   + ("" if advanced_mode else " Add -vv to your command to retry with a longer timeout."))
                finally:
                    if not advanced_mode:
                        self.__client.api.timeout = default_timeout
            if docker_containers is None:
                docker_containers = self.__client.api.containers(all=True, filters=filters)
        except APIError as err:
            logger.debug(err)
            logger.critical(err.explanation)
            raise RuntimeError
        except ReadTimeout:
            logger.critical("Received a timeout error... Unable to list containers, retry later.")
            raise RuntimeError

        containers = []
        if docker_containers is not None:
            for container in docker_containers:
                if sparse:
                    if len(container.get("Names", [])) > 0:
                        container["Name"] = container["Names"][0]
                    containers.append(self.__client.containers.prepare_model(container))
                    continue
                # Inspect the container for full information
                full_container = self.__client.containers.get(container["Id"])
                # Add missing info from the inspect action
                full_container.attrs["SizeRw"] = container.get("SizeRw")
                full_container.attrs["SizeRootFs"] = container.get("SizeRootFs")
                containers.append(full_container)
        return containers

    async def listContainers(self, with_size: bool = False) -> List[ExegolContainer]:
        """List available docker containers.
        The containers size is only computed on demand (with_size) as it can be very slow with heavy containers.
        Return a list of ExegolContainer"""
        if self.__containers is None or (with_size and not self.__containers_with_size):
            logger.verbose("Loading Exegol containers")
            self.__containers = []
            self.__containers_with_size = with_size
            try:
                docker_containers = self.__list_api_container("exegol-", with_size=with_size)
            except APIError as err:
                logger.debug(err)
                logger.critical(err.explanation)
                # Not reachable, critical logging will exit
                return  # type: ignore
            except ReadTimeout:
                logger.critical("Received a timeout error, Docker is busy... Unable to list containers, retry later.")
                return  # type: ignore
            for container in docker_containers:
                self.__containers.append(ExegolContainer(container))
            # Refresh the container names used by the CLI autocompletion
            DataCache().update_container_cache([c.name for c in self.__containers])
        return self.__containers

    def createContainer(self, model: ExegolContainerTemplate, temporary: bool = False) -> ExegolContainer:
        """Create an Exegol container from an ExegolContainerTemplate configuration.
        Return an ExegolContainer if the creation was successful."""
        logger.info("Creating new exegol container")
        model.prepare()
        logger.debug(model)
        # Preload docker volume before container creation
        for volume in model.config.getVolumes():
            if volume.get('Type', '?') == "volume":
                docker_volume = self.__loadDockerVolume(volume_path=volume['Source'], volume_name=volume['Target'])
                if docker_volume is None:
                    logger.warning(f"Error while creating docker volume '{volume['Target']}'")
        entrypoint, command = model.config.getEntrypointCommand()
        logger.debug(f"Entrypoint: {entrypoint}")
        logger.debug(f"Cmd: {command}")
        # The 'create' function must be called to create a container without starting it
        # in order to hot patch the entrypoint.sh with wrapper features (the container will be started after postCreateSetup)
        docker_create_function = self.__client.containers.create
        docker_args = {"image": model.image.getDockerRef(),
                       "entrypoint": entrypoint,
                       "command": command,
                       "detach": True,
                       "name": model.getContainerName(),
                       "hostname": model.config.hostname,
                       "extra_hosts": model.config.getExtraHost(),
                       "devices": model.config.getDevices(),
                       "environment": model.config.getEnvs(),
                       "labels": model.config.getLabels(),
                       "ports": model.config.getPorts(),
                       "privileged": model.config.getPrivileged(),
                       "cap_add": model.config.getCapabilities(),
                       "sysctls": model.config.getSysctls(),
                       "shm_size": model.config.shm_size,
                       "stdin_open": model.config.interactive,
                       "tty": model.config.tty,
                       "mounts": model.config.getVolumes(),
                       "userns_mode": "host",
                       "working_dir": model.config.getWorkingDir()}
        # Add networking args
        if model.config.isNetworkDisabled():
            docker_args["network_disabled"] = True
        else:
            docker_args["network"], network_driver = model.config.getNetwork()
            if (docker_args["network"] is not None and
                    network_driver is not None and
                    not self.networkExist(cast(str, docker_args["network"]))):
                if not self.createNetwork(network_name=cast(str, docker_args["network"]), driver=network_driver):
                    logger.critical("Unable to create the dedicated network for the new container. Aborting.")

        # Handle temporary arguments
        if temporary:
            # Only the 'run' function support the "remove" parameter
            docker_create_function = self.__client.containers.run
            docker_args["remove"] = temporary
            docker_args["auto_remove"] = temporary

        # Create container
        try:
            container = docker_create_function(**docker_args)
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to create container, retry later.")
            raise RuntimeError
        except APIError as err:
            if err.explanation is None:
                err.explanation = ''
            elif type(err.explanation) is bytes:
                err.explanation = cast(bytes, err.explanation).decode('utf-8')
            message = err.explanation.replace('[', '\\[')
            if message is not None:
                message = message.replace('[', '\\[')
                logger.error(f"Docker error received: {message}")
            logger.debug(err)
            model.rollback()
            try:
                container = self.__list_api_container(model.getContainerName(), sparse=True)
                for c in container:
                    if c.name == model.getContainerName():  # Search for exact match
                        c.remove()
                        logger.debug("Container removed")
            except APIError as e:
                logger.debug(f"Error while removing container: {e}")
            try:
                if docker_args.get("network") is not None and self.removeNetwork(cast(str, docker_args["network"])):
                    logger.debug("Network removed")
            except (ValueError, APIError) as e:
                logger.debug(f"Error while removing dedicated network: {e}")
            logger.critical("Error while creating exegol container. Exiting.")
            raise RuntimeError
        if container is not None:
            logger.success("Exegol container successfully created!")
        else:
            logger.critical("Unknown error while creating exegol container. Exiting.")
            raise RuntimeError
        if not temporary:
            # Temporary containers are auto-removed by docker without any callback, they must never be cached
            DataCache().add_container_cache(model.name)
        return ExegolContainer(container, model)

    def getContainer(self, tag: str) -> ExegolContainer:
        """Get an ExegolContainer from tag name."""
        try:
            # Fetch potential container match from DockerSDK
            container = self.__list_api_container(f"exegol-{tag}")
        except APIError as err:
            logger.debug(err)
            logger.critical(err.explanation)
            # Not reachable, critical logging will exit
            return  # type: ignore
        # Check if there is at least 1 result. If no container was found, raise ObjectNotFound.
        if len(container) == 0:
            # Handle case-insensitive OS
            if EnvInfo.isWindowsHost() or EnvInfo.isMacHost():
                # First try to fetch the container as-is (for retroactive support with old container with uppercase characters)
                # If the user's input didn't match any container, try to force the name in lowercase if not already tried
                lowered_tag = tag.lower()
                if lowered_tag != tag:
                    return self.getContainer(lowered_tag)
            raise ObjectNotFound
        # Filter results with exact name matching
        for c in container:
            if c.name == f"exegol-{tag}":
                # When the right container is found, select it and stop the search
                return ExegolContainer(c)
        # When there is some close container's name,
        # docker may return some results but none of them correspond to the request.
        # In this case, ObjectNotFound is raised
        raise ObjectNotFound

    def removeContainerById(self, container_id: str) -> bool:
        """Get an ExegolContainer from its ID"""
        try:
            c = self.__client.containers.get(container_id)
        except NotFound:
            raise ObjectNotFound
        except APIError as err:
            logger.debug(err)
            logger.critical(err.explanation)
            raise RuntimeError
        # The name must be resolved before the removal, only the id is supplied to this method
        removed_name = c.name.removeprefix("exegol-")
        try:
            c.reload()
            if c.status in ("running", "paused"):
                c.stop()
            c.remove()
        except APIError as err:
            logger.debug(err)
            logger.critical(err.explanation)
            raise RuntimeError
        DataCache().remove_container_cache(removed_name)
        return True

    def isContainerExist(self, container_id: str) -> Optional[str]:
        """
        Test if a container still exists from its ID.
        :param container_id:
        :return: Return the name of the container if it still exists, None if it doesn't exist anymore.
        """
        try:
            c = self.__client.containers.get(container_id)
            return c.name
        except NotFound:
            return None
        except APIError as err:
            logger.debug(err)
            logger.critical(err.explanation)
        return None

    # # # Volumes Section # # #

    def __loadDockerVolume(self, volume_path: str, volume_name: str) -> Volume:
        """Load or create a docker volume for exegol containers
        (must be created before the container, SDK limitation)
        Return the docker volume object"""
        try:
            os.makedirs(volume_path, exist_ok=True)
        except PermissionError:
            logger.error("Unable to create the volume folder on the filesystem locally.")
            logger.critical(f"Insufficient permission to create the folder: {volume_path}")
        try:
            # Check if volume already exist
            volume = self.__client.volumes.get(volume_name)
            path = volume.attrs.get('Options', {}).get('device', '')
            if path != volume_path:
                try:
                    self.__client.api.remove_volume(name=volume_name)
                    raise NotFound('Volume must be reloaded')
                except APIError as e:
                    if e.status_code == 409:
                        logger.warning("The path of the volume specified by the user is not the same as in the existing docker volume. "
                                       "The user path will be [red]ignored[/red] as long as the docker volume already exists.")
                        logger.verbose("The volume is already used by some container and cannot be automatically removed.")
                        logger.debug(e.explanation)
                    else:
                        raise NotFound('Volume must be reloaded')
                except ReadTimeout:
                    logger.error(f"Received a timeout error, Docker is busy... Volume {volume_name} cannot be automatically removed. Please, retry later the following command:{os.linesep}"
                                 f"    [orange3]docker volume rm {volume_name}[/orange3]")
        except NotFound:
            try:
                # Creating a docker volume bind to a host path
                # Docker volume are more easily shared by container
                # Docker volume can load data from container image on host's folder creation
                volume = self.__client.volumes.create(volume_name, driver="local",
                                                      driver_opts={'o': 'bind',
                                                                   'device': volume_path,
                                                                   'type': 'none'})
            except APIError as err:
                logger.error(f"Error while creating docker volume '{volume_name}'.")
                logger.debug(err)
                logger.critical(err.explanation)
                raise RuntimeError
            except ReadTimeout:
                logger.critical(f"Received a timeout error, Docker is busy... Volume {volume_name} cannot be created.")
                raise RuntimeError
        except APIError as err:
            logger.critical(f"Unexpected error by Docker SDK : {err}")
            raise RuntimeError
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to enumerate volume, retry later.")
            raise RuntimeError
        return volume

    # # # Network Section # # #

    def listAttachableNetworks(self) -> List[Network]:
        """List every non-default networks"""
        networks = []
        try:
            networks = self.__client.networks.list()
        except APIError as e:
            raise e
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to enumerate volume, retry later.")
        for net in networks.copy():
            if net.name in ExegolNetwork.DEFAULT_DOCKER_NETWORK:
                networks.remove(net)
        return networks

    def listExegolNetworks(self) -> List[Network]:
        """List every exegol networks"""
        networks = []
        try:
            networks = self.__client.networks.list(filters={"label": "source=exegol"})
        except APIError as e:
            raise e
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to enumerate volume, retry later.")
        return networks

    def getNetwork(self, network_name: str, exegol_only: bool = False) -> Optional[Network]:
        """Find a specific network"""
        networks: List[Network] = []
        filter = {}
        if exegol_only:
            filter["label"] = "source=exegol"
        try:
            networks = self.__client.networks.list(names=network_name, filters=filter)
        except APIError as e:
            raise e
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to enumerate volume, retry later.")
        for net in networks:
            # Search for an exact match
            if net.name == network_name:
                return net
        return None

    def networkExist(self, network_name: str) -> bool:
        """Return True is the supplied network name exist"""
        if network_name in ExegolNetwork.DEFAULT_DOCKER_NETWORK:
            # Built-in network modes always exist, podman accepts them but doesn't list them as networks
            return True
        return self.getNetwork(network_name) is not None

    def __listDockerNetworks(self) -> List[str]:
        """List every docker network"""
        networks = []
        try:
            networks = self.__client.networks.list()
        except APIError as e:
            raise e
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to enumerate volume, retry later.")
        networks_range = []
        for net in networks:
            net_config = net.attrs.get('IPAM', {}).get('Config', [])
            if net_config is not None and len(net_config) > 0:
                net_range = net_config[0].get('Subnet')
                if net_range:
                    networks_range.append(net_range)

        return networks_range

    def createNetwork(self, network_name: str, driver: str) -> bool:
        """Create a new exegol network"""
        docker_networks = self.__listDockerNetworks()
        # Range and netmask are one decision: resolve both once (resolve() is not memoised).
        # Both arrive already validated by the profile-UserConfig tier, so nothing is re-parsed.
        dedicated_range = OptionResolver().get(OptionKey.NETWORK_DEDICATED_RANGE)
        default_netmask = OptionResolver().get(OptionKey.NETWORK_DEFAULT_NETMASK)
        ip_pool = IPAMPool(subnet=str(NetworkUtils.get_next_available_range(
            dedicated_range,
            default_netmask,
            docker_networks)))
        config = IPAMConfig(pool_configs=[ip_pool])
        try:
            network: Network = self.__client.networks.create(name=network_name, driver=driver, labels={"source": "exegol"}, check_duplicate=True, ipam=config)
            return True
        except APIError as e:
            if e.status_code == 409:
                logger.error("This network already exist.")
                return False
            raise e
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to enumerate volume, retry later.")
        return False

    def removeNetwork(self, network_name: Optional[str] = None, network: Optional[Network] = None) -> bool:
        """Remove exegol network"""
        if network is None:
            if network_name is None:
                raise ValueError("One of the parameter must be supplied.")
            elif network_name in ExegolNetwork.DEFAULT_DOCKER_NETWORK:
                # Default docker driver cannot be deleted
                return False
            network = self.getNetwork(network_name, exegol_only=True)

        if network is not None:
            if network.name in ExegolNetwork.DEFAULT_DOCKER_NETWORK:
                # Default docker driver cannot be deleted
                return False
            try:
                network.remove()
                logger.success(f"Dedicated network successfully removed.")
                return True
            except NotFound:
                logger.verbose(f"The dedicated network {network.name} was already removed.")
            except APIError as e:
                logger.error(f"The associated dedicated network cannot be automatically removed. "
                             f"You have to delete it manually ({network.name}). Error: {e.explanation}")
        else:
            logger.info(f"The network {network_name} will not be deleted. Only exegol network can be automatically deleted.")
        return False

    # # # Image Section # # #

    async def listImages(self, include_version_tag: bool = False, include_locked: bool = False, include_custom: bool = False) -> List[ExegolImage]:
        """List available docker images.
        Return a list of ExegolImage"""
        if self.__images is None:
            logger.verbose("Loading Exegol images")
            async with ExegolStatus(f"Loading Exegol images", spinner_style="blue") as s:
                TaskManager.add_task(
                    SupabaseUtils.list_all_images(OptionResolver().get(OptionKey.ARCH)),
                    TaskManager.TaskId.RemoteImageList)
                TaskManager.add_task(
                    self.__listOfficialLocalImages(),
                    TaskManager.TaskId.LocalImageList)
                remote_images: List[SupabaseImage]
                local_images: List[Image]
                remote_images, local_images = await TaskManager.gather(TaskManager.TaskId.RemoteImageList, TaskManager.TaskId.LocalImageList)
                # Resolved once so the guard and the loop see the same list. The Enterprise
                # gate already ran in ProfileUserConfigTier: do not re-gate nor bypass it here.
                custom_images = OptionResolver().get(OptionKey.CUSTOM_IMAGES)
                if include_custom and len(custom_images) > 0:
                    s.update(status=f"Retrieving [green]custom[/green] images")
                    for custom in custom_images:
                        local_images.extend(await self.__listCustomLocalImages(custom))
                    logger.verbose("Retrieved [green]custom[/green] images")
                local_images_with_size = [ExegolImage(docker_image=img, meta_size=self.__resolve_image_size(img)) for img in local_images]
                self.__images = ExegolImage.mergeImages(remote_images, local_images_with_size)
        result = self.__images
        assert result is not None
        # Caching latest images
        TaskManager.add_task(
            DataCache().update_image_cache([img for img in result if not img.isVersionSpecific()])
        )
        if not (logger.isEnabledFor(ExeLog.VERBOSE) or include_locked):
            # ToBeRemoved images are only shown in verbose mode
            result = [i for i in result if not i.isLocked()]
        if not include_version_tag:
            # Version specific images not installed are excluded by default
            result = [img for img in result if not img.isVersionSpecific() or img.isInstall()]
        return result

    async def getOfficialImageFromList(self, tag: str) -> ExegolImage:
        """Get an ExegolImage from tag name."""
        # Fetch every official images available
        images = await self.listImages(include_version_tag=True, include_locked=True)
        match: Optional[ExegolImage] = None
        # image tag without version
        tag_only = tag.split('-')[0] if '-' in tag else None
        tag_only_match: Optional[ExegolImage] = None
        # Find a match
        for i in images:
            if i.getName() == tag:
                # If there is a locked image keep it as default
                if i.isLocked():
                    match = i
                else:
                    # Return the first non-outdated image
                    return i
            elif tag_only is not None and i.getName() == tag_only:
                tag_only_match = i
        # If there is any match without lock (outdated) status, return the last outdated image found.
        if match is not None:
            return match
        # If the version specific image is not found, return the latest version
        if tag_only_match is not None:
            tag_only_match.setupAsLegacy(tag)
            return tag_only_match
        # If there is no match at all, raise ObjectNotFound to handle the error
        raise ObjectNotFound

    def __getImage(self, image_name: str) -> Optional[Image]:
        """Get a specific local image from docker"""
        logger.debug(f"Trying to get {image_name} from docker")
        try:
            return self.__client.images.get(image_name)
            # DockerSDK image get is an exact matching, no need to add more check
        except APIError as err:
            if err.status_code == 404:
                pass
            else:
                logger.critical(f"Error on image loading: {err}")
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to list images, retry later.")
        return None

    async def getInstalledImage(self, tag: str, repository: Optional[str] = None, skip_cache: bool = False) -> ExegolImage:
        """Get an already installed ExegolImage from tag name."""
        try:
            if not skip_cache and self.__images is not None:
                # Try to find image from cache
                for img in self.__images:
                    if img.getName() == tag:
                        if not img.isInstall() or not img.isUpToDate():
                            # Refresh local image status in case of installation/upgrade operations
                            self.__findImageMatch(img)
                        return img
            # Load image
            docker_local_image = None
            search = [f"{i}:{tag}" for i in ConstantConfig.OFFICIAL_REPOSITORIES] if repository is None else [f"{repository}:{tag}"]
            if "/" in tag and SessionHandler().enterprise_feature_access():
                search.insert(0, tag)
            for image_name in search:
                docker_local_image = self.__getImage(image_name)
                if docker_local_image is not None:
                    break
            if docker_local_image is None:
                # try to find it in recovery mode
                logger.verbose("Unable to find your image. Trying to find in recovery mode.")
                recovery_images = self.__findLocalRecoveryImages(include_untag=True)
                match = []
                for img in recovery_images:
                    if ExegolImage.parseAliasTagName(img) == tag:
                        match.append(ExegolImage(docker_image=img, meta_size=self.__resolve_image_size(img)))
                if len(match) == 1:
                    return match[0]
                elif len(match) > 1:
                    return cast(ExegolImage, await ExegolTUI.selectFromTable(match, object_type=ExegolImage))
                raise ObjectNotFound
            return await ExegolImage(docker_image=docker_local_image, meta_size=self.__resolve_image_size(docker_local_image)).autoLoad()
        except ObjectNotFound:
            logger.critical(f"The desired image is not installed or do not exist ({repository + ':' if repository else ''}{tag}). Exiting.")
        return  # type: ignore

    def __resolve_image_size(self, image: Image) -> Tuple[Optional[int], Optional[int]]:
        """Resolve image unpacked size and disk usage when using overlayfs"""
        image_id = image.id
        if image_id is None:
            raise RuntimeError
        disk_usage, unpacked_size= None, None
        if EnvInfo.isContainerdSnapshotter():
            # On affected daemons the 'Size' attribute reports the compressed size of the image,
            # the disk usage must then be fetched from /system/df. Remove when support of these versions is dropped.
            if EnvInfo.hasWrongImageSizeAttr():
                disk_usage = self.__getDiskUsage(image_id)
            unpacked_size = self.__getUnpackedSize(image_id)
        return unpacked_size, disk_usage

    def __getUnpackedSize(self, image_id: str) -> Optional[int]:
        """Compute the unpacked image size from the sum of every layer size."""
        try:
            return sum(layer.get("Size") or 0 for layer in self.__client.api.history(image_id))
        except (APIError, ReadTimeout) as e:
            logger.debug(f"Unable to fetch the image history of {image_id}: {e}")
            return None

    def __getDiskUsage(self, image_id: str) -> Optional[int]:
        """Fetch the on-disk usage of the image, only available with the containerd snapshotter."""
        if self.__docker_df_cache is None:
            try:
                df_data = self.__client.api.df()
                self.__docker_df_cache = {img["Id"]: img["Size"] for img in (df_data.get("Images") or [])}
            except (APIError, ReadTimeout) as e:
                logger.debug(f"Unable to fetch the docker disk usage: {e}")
                self.__docker_df_cache = {}
        return self.__docker_df_cache if self.__docker_df_cache is None else self.__docker_df_cache.get(image_id)

    async def __listLocalImages(self, image_name: str, tag: Optional[str] = None) -> Tuple[List[Image], Set[str]]:
        logger.debug("Fetching local image tags, digests (and other attributes)")
        try:
            image_full_name = image_name + ("" if tag is None else f":{tag}")
            images = self.__client.images.list(image_full_name, filters={"dangling": False, "label": [f"{ExegolImage.Labels.app.value}=Exegol"]})
        except APIError as err:
            logger.debug(err)
            logger.critical(err.explanation)
            # Not reachable, critical logging will exit
            return  # type: ignore
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to list local images, retry later.")
            return  # type: ignore
        # Filter out image non-related to the right repository
        result = []
        ids = set()
        for img in images:
            # len tags = 0 handle exegol <none> images (nightly image lost their tag after update)
            if len(ExegolImage.getRepoTags(img)) == 0 or \
                    image_name in [repo_tag.split(':')[0] for repo_tag in ExegolImage.getRepoTags(img)]:
                result.append(img)
                ids.add(img.id)
        return result, ids

    async def __listOfficialLocalImages(self, tag: Optional[str] = None) -> List[Image]:
        """List local docker images already installed.
        Return a list of docker images objects"""
        result = []
        ids = set()
        for repository in ConstantConfig.OFFICIAL_REPOSITORIES:
            sub_result, sub_ids = await self.__listLocalImages(repository, tag)
            result.extend(sub_result)
            ids.update(sub_ids)

        # Try to find lost Exegol images
        recovery_images = self.__findLocalRecoveryImages()
        for img in recovery_images:
            # Docker can keep track of 2 images maximum with RepoTag or RepoDigests, after it's hard to track origin without labels, so this recovery option is "best effort"
            if img.id in ids:
                # Skip image from other repo and image already found
                logger.debug(f"Duplicate found in recovery mode! {img}")
                continue
            else:
                result.append(img)
                ids.add(img.id)
        return result

    async def __listCustomLocalImages(self, image_name: str, tag: Optional[str] = None) -> List[Image]:
        """List local docker images already installed.
        Return a list of docker images objects"""
        result, _ = await self.__listLocalImages(image_name, tag)
        return result

    def __findLocalRecoveryImages(self, include_untag: bool = False) -> List[Image]:
        """This method try to recovery untagged docker images.
        Set include_untag option to recover images with a valid RepoDigest (no not dangling) but without tag."""
        try:
            # Try to find lost Exegol images
            recovery_images = self.__client.images.list(filters={"dangling": True})
            if include_untag:
                for image_name in ConstantConfig.OFFICIAL_REPOSITORIES:
                    recovery_images += self.__client.images.list(image_name, filters={"dangling": False})
        except APIError as err:
            logger.debug(f"Error occurred in recovery mode: {err}")
            return []
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to enumerate lost images, retry later.")
            return  # type: ignore
        result = []
        id_list = set()
        for img in recovery_images:
            # Docker can keep track of 2 images maximum with RepoTag or RepoDigests, after it's hard to track origin without labels, so this recovery option is "best effort"
            repo_tags = img.attrs.get('RepoTags')
            repo_digest = img.attrs.get('RepoDigests')
            if repo_tags is not None and len(repo_tags) > 0 or (not include_untag and repo_digest is not None and len(repo_digest) > 0) or img.id in id_list:
                # Skip image from other repo and image already found
                continue
            if img.labels is not None and img.labels.get(ExegolImage.Labels.app.value, '') == "Exegol":
                result.append(img)
                id_list.add(img.id)
        return result

    def __findImageMatch(self, remote_image: ExegolImage) -> None:
        """From a Remote ExegolImage, try to find a local match (using Remote DigestID).
        This method is useful if the image repository name is also lost"""
        remote_id = remote_image.getLatestRemoteId()
        if not remote_id:
            logger.debug("Latest remote id is not available... Falling back to the current remote id.")
            remote_id = remote_image.getRemoteId()
        try:
            logger.debug(f"Search image match for {remote_image.getRepository()}@{remote_id}")
            docker_image = self.__client.images.get(f"{remote_image.getRepository()}@{remote_id}")
        except ImageNotFound:
            # Fallback to get from tag for legacy image
            docker_image = self.__getImage(remote_image.getFullName())
            if docker_image is None:
                raise ObjectNotFound
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to find a specific image, retry later.")
            raise RuntimeError
        remote_image.resetDockerImage()
        remote_image.setDockerObject(docker_image, meta_size=self.__resolve_image_size(docker_image))

    async def downloadImage(self, image: ExegolImage, install_mode: bool = False) -> bool:
        """Download/pull an ExegolImage"""
        # Not a snapshot: WebRegistryUtils may switch offline mode on mid-process, and get() sees it.
        if OptionResolver().get(OptionKey.OFFLINE_MODE):
            logger.critical("It's not possible to download a docker image in offline mode ...")
            return False
        if ExegolImage.UNKNOWN_STATUS in image.getStatus():
            logger.warning("This image cannot be downloaded at this time. Please try again later.")
            return False
        auth_config: Optional[dict] = None
        if await image.pullAuthNeeded():
            auth_config = await SessionHandler().get_registry_auth(image.getRepository(), image.getName())
        # Switch to install mode if the selected image is not already installed
        install_mode = install_mode or not image.isInstall()
        logger.info(f"{'Installing' if install_mode else 'Updating'} exegol image : {image.getName()}")
        name = image.updateCheck()
        if name is not None:
            download_size = '' if 'N/A' in image.getDownloadSize() else f" a [cyan1]~{image.getDownloadSize()}[/cyan1]"
            logger.info(f"Pulling compressed image, starting{download_size} download :satellite:")
            logger.info(f"Once downloaded and uncompressed, the image will take [cyan1]~{image.getRealSizeRaw()}[/cyan1] on disk :floppy_disk:")
            logger.debug(f"Downloading {image.getRepository()}:{name} ({image.getArch()})")
            try:
                await ExegolTUI.downloadDockerLayer(
                    self.__client.api.pull(repository=image.getRepository(),
                                           tag=name,
                                           stream=True,
                                           decode=True,
                                           platform="linux/" + image.getArch(),
                                           auth_config=auth_config))
                logger.success(f"Image successfully {'installed' if install_mode else 'updated'}")
                # Remove old image
                if not install_mode and image.isInstall() and OptionResolver().get(OptionKey.AUTO_REMOVE_IMAGES):
                    await self.removeImage(image, upgrade_mode=not install_mode)
                return True
            except APIError as err:
                if err.status_code == 500:
                    if err.explanation == "unauthorized":
                        logger.error("Permission denied! You cannot download this image, you need a valid Exegol license.")
                    else:
                        logger.error(f"Error: {err.explanation}")
                        logger.error(f"Error while contacting docker registry. Aborting.")
                elif err.status_code == 404:
                    if image.getRepository() == ConstantConfig.IMAGE_NAME and image.getName() != 'nightly':
                        logger.warning("This image version was not found, retrying on legacy registry.")
                        image.setRepository(ConstantConfig.COMMUNITY_IMAGE_NAME)
                        return await self.downloadImage(image, install_mode=install_mode)
                    logger.critical(f"The image has not been found on the docker registry: {err.explanation}")
                else:
                    logger.debug(f"Error: {err}")
                    logger.critical(f"An error occurred while downloading this image: {err.explanation}")
            except ReadTimeout:
                logger.critical(f"Received a timeout error, Docker is busy... Unable to download {name} image, retry later.")
        return False

    async def downloadVersionTag(self, image: ExegolImage) -> Union[ExegolImage, str]:
        """Pull a docker image for a specific version tag and return the corresponding ExegolImage"""
        if OptionResolver().get(OptionKey.OFFLINE_MODE):
            logger.critical("It's not possible to download a docker image in offline mode ...")
            return ""
        auth_config: Optional[dict] = None
        if await image.pullAuthNeeded():
            auth_config = await SessionHandler().get_registry_auth(image.getRepository(), image.getLatestVersionName())
        try:
            image = self.__client.images.pull(repository=image.getRepository(),
                                              tag=image.getLatestVersionName(),
                                              platform="linux/" + image.getArch(),
                                              auth_config=auth_config)
            return ExegolImage(docker_image=image, isUpToDate=True, meta_size=self.__resolve_image_size(image))
        except APIError as err:
            if err.status_code == 500:
                return f"error while contacting docker registry: {err.explanation}"
            elif err.status_code == 404:
                return f"matching tag doesn't exist: {err.explanation}"
            else:
                logger.debug(f"Error: {err}")
                return f"an unknown error occurred while downloading this image : {err.explanation}"
        except ReadTimeout:
            logger.critical(f"Received a timeout error, Docker is busy... Unable to download an image tag, retry later the following command:{os.linesep}"
                            f"    [orange3]docker pull --platform linux/{image.getArch()} {image.getRepository()}:{image.getLatestVersionName()}[/orange3].")
            return  # type: ignore

    def createLocalLastestImageTag(self, image: ExegolImage) -> None:
        """After installing a version-specific image, check if the latest tag already exists.
        If not, add the latest tag to the local image to show the "update available" status"""
        latest_local_image = self.__getImage(image.getFullVersionName())
        if latest_local_image is None:
            logger.critical(f"Unable to find locally the image {image.getFullVersionName()}.")
            return
        try:
            self.__client.api.tag(latest_local_image.id, ConstantConfig.IMAGE_NAME, image.getName().split('-')[0])
        except APIError as err:
            logger.critical(f"An unknown error occurred while tagging the image as latest: {err.explanation}")
        except ReadTimeout:
            logger.critical(f"Received a timeout error, Docker is busy... Unable to download an image tag, retry later the following command:{os.linesep}"
                            f"    [orange3]docker pull --platform linux/{image.getArch()} {image.getRepository()}:{image.getLatestVersionName()}[/orange3].")

    async def removeImage(self, image: ExegolImage, upgrade_mode: bool = False, silent_error: bool = False) -> bool:
        """Remove an ExegolImage from disk"""
        tag = image.removeCheck()
        if tag is None:  # Skip removal if image is not installed locally.
            return False
        async with ExegolStatus(f"Removing {'previous ' if upgrade_mode else ''}image [green]{image.getName()}[/green]...", spinner_style="blue"):
            try:
                if not image.isVersionSpecific() and image.getInstalledVersionName() != image.getName() and not upgrade_mode:
                    # Docker can't remove multiple images at the same tag, version specific tag must be remove first
                    logger.debug(f"Removing image {image.getFullVersionName()}")
                    if not self.__remove_image(image.getFullVersionName()):
                        logger.critical(f"An error occurred while removing this image : {image.getFullVersionName()}")
                logger.debug(f"Removing image {image.getLocalId()} ({image.getFullVersionName() if upgrade_mode else image.getFullName()})")
                if self.__remove_image(image.getLocalId()):
                    logger.verbose(f"Removing {'previous ' if upgrade_mode else ''}image [green]{image.getName()}[/green]...")
                    logger.success(f"{'Previous d' if upgrade_mode else 'D'}ocker image successfully removed.")
                    return True
            except APIError as err:
                # Handle docker API error code
                logger.verbose(err.explanation)
                if silent_error and not logger.isEnabledFor(ExeLog.VERBOSE):
                    return False
                if err.status_code == 409:
                    if upgrade_mode:
                        logger.error(f"The '{image.getName()}' image cannot be deleted yet, "
                                     "all containers using this old image must be deleted first.")
                    else:
                        logger.error(f"The '{image.getName()}' image cannot be deleted because "
                                     f"it is currently used by a container. Aborting.")
                elif err.status_code == 404:
                    logger.error(f"This image doesn't exist locally {image.getLocalId()} ({image.getFullName()}). Aborting.")
                else:
                    logger.critical(f"An error occurred while removing this image : {err}")
        return False

    def __remove_image(self, image_name: str) -> bool:
        """
        Handle docker image removal with timeout support
        :param image_name: Name of the docker image to remove
        :return: True is removal successful and False otherwise
        """
        try:
            self.__client.images.remove(image_name, force=False, noprune=False)
            return True
        except (ReadTimeout, requests.exceptions.ConnectionError):
            logger.warning("The deletion of the image has timeout. Docker is still processing the removal, please wait.")
            max_retry = 10
            wait_time = 5
            for i in range(5):
                try:
                    _ = self.__client.images.get(image_name)
                    # DockerSDK image getter is an exact matching, no need to add more check
                except APIError as err:
                    if err.status_code == 404:
                        return True
                    else:
                        logger.debug(f"Unexpected error after timeout: {err}")
                except (ReadTimeout, requests.exceptions.ConnectionError):
                    wait_time = wait_time + wait_time * i
                    logger.info(f"Docker timeout again ({i + 1}/{max_retry}). Next retry in {wait_time} seconds...")
                    sleep(wait_time)  # Wait x seconds before retry
            logger.error(f"The deletion of the image '{image_name}' has timeout, the deletion may be incomplete.")
        return False

    async def buildImage(self, tag: str, build_profile: Optional[str], build_dockerfile: Optional[str], dockerfile_path: str) -> None:
        """Build a docker image from source"""
        if OptionResolver().get(OptionKey.OFFLINE_MODE):
            logger.critical("It's not possible to build a docker image in offline mode. The build process need access to internet ...")
            raise RuntimeError
        logger.info(f"Building exegol image : {tag}")
        if build_profile is None or build_dockerfile is None:
            build_profile = "full"
            build_dockerfile = "Dockerfile"
        logger.info("Starting build. Please wait, this will be long.")
        # Resolved once so the log, the host check and the build platform agree.
        target_arch = OptionResolver().get(OptionKey.ARCH)
        logger.verbose(f"Creating build context from [gold]{dockerfile_path}[/gold] with "
                       f"[green][b]{build_profile}[/b][/green] profile ({target_arch}).")
        if EnvInfo.arch != target_arch:
            logger.warning("Building an image for a different host architecture can cause unexpected problems and slowdowns!")
        try:
            # path is the directory full path where Dockerfile is.
            # tag is the name of the final build
            # dockerfile is the Dockerfile filename
            await ExegolTUI.buildDockerImage(
                self.__client.api.build(path=dockerfile_path,
                                        dockerfile=build_dockerfile,
                                        tag=f"{ConstantConfig.COMMUNITY_IMAGE_NAME}:{tag}",
                                        buildargs={"TAG": tag,
                                                   "VERSION": "local",
                                                   "BUILD_PROFILE": build_profile,
                                                   "BUILD_DATE": datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ')},
                                        platform="linux/" + target_arch,
                                        rm=True,
                                        forcerm=True,
                                        pull=True,
                                        decode=True))
            logger.success(f"Exegol image successfully built")
        except APIError as err:
            logger.debug(f"Error: {err}")
            if err.status_code == 500:
                logger.error(f"Error: {err.explanation}")
                logger.error("Error while contacting docker hub. You probably don't have internet. Aborting.")
                logger.debug(f"Error: {err}")
            else:
                logger.critical(f"An error occurred while building this image : {err}")
        except ReadTimeout:
            logger.critical("Received a timeout error, Docker is busy... Unable to build the local image, retry later.")
            raise RuntimeError
