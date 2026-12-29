import os
from argparse import Namespace
from typing import List, Optional, Tuple, Union, Dict, cast

from rich.markup import escape

from exegol.console.ConsoleFormat import richLen
from exegol.config.EnvInfo import EnvInfo
from exegol.utils.ExeLog import logger


def _help_literal(value: object) -> str:
    """Escape one user-supplied value for a help string: `%` for argparse's `%`-expansion, `[` for rich markup.

    Apply exactly once, to a single value, never to an assembled help string (that would
    render a literal `%%`).
    """
    return escape(str(value).replace("%", "%%"))


class Option:
    """This object allows to define and configure an argparse parameter"""

    def __init__(self, *args, dest: Optional[str] = None, **kwargs) -> None:
        """Generic class to handle Key:Value object directly from the constructor"""
        # Set arguments to the object to save every setting, these values will be sent to the argparser
        self.args = args
        self.kwargs = kwargs
        if dest is not None:
            self.kwargs["dest"] = dest
        self.dest = dest

    def __repr__(self) -> str:
        """This overload allows to format the name of the object.
        Mainly used by developers to easily identify objects"""
        return f"Option: {str(self.dest) if self.dest is not None else self.kwargs.get('metavar', 'Option not found')}"


class GroupArg:
    """This object allows you to group a set of options within the same group"""

    def __init__(self, *options, title: Optional[str] = None, description: Optional[str] = None,
                 is_global: bool = False) -> None:
        self.title = title
        self.description = description
        self.options: Tuple[Dict[str, Union[Option, bool]]] = cast(Tuple[Dict[str, Union[Option, bool]]], options)
        self.is_global = is_global

    def __repr__(self) -> str:
        """This overload allows to format the name of the object.
        Mainly used by developers to easily identify objects"""
        return f"GroupArg: {self.title}"


class Command:
    """The Command class is the root of all CLI actions"""

    # Set to False on actions that must be able to run without a working docker daemon
    require_docker: bool = True
    # Set to True on actions whose stdout is machine-readable data (i.e. meant to be redirected to a file).
    # Every log message is sent to stderr instead, to keep the redirected output clean.
    stdout_is_data: bool = False

    def __init__(self) -> None:
        # Root command usages (can be overwritten by subclasses to display different use cases)
        self._pre_usages = ""
        self._usages = {
            "Get specific help and examples (e.g. [bright_blue]start[/bright_blue])": "exegol [bright_blue]start[/bright_blue] -h",
            "Show essential information (Exegol images & containers)": "exegol info",
            "Install the [bright_blue]full[/bright_blue] image": "exegol install [bright_blue]full[/bright_blue]",
            "Create a [blue]demo[/blue] container using the [bright_blue]full[/bright_blue] image and get a shell": "exegol start [blue]demo[/blue] [bright_blue]full[/bright_blue]",
            "Create a container with the [green]full graphical desktop[/green]": "exegol start [blue]demo[/blue] [bright_blue]full[/bright_blue] [green]--desktop[/green]",
            "Remove the [blue]demo[/blue] container": "exegol remove [blue]demo[/blue]",
        }
        self._post_usages = ""

        # Name of the object
        self.name = type(self).__name__.lower()
        # Global parameters
        # Only used by dockerhub registry
        #self.verify = Option("-k", "--insecure",
        #                     dest="verify",
        #                     action="store_false",
        #                     default=True,
        #                     required=False,
        #                     help="Allow insecure server connections for web requests, "
        #                          "e.g. when fetching info from DockerHub "
        #                          "(default: [green]Secure[/green])")
        self.quiet = Option("-q", "--quiet",
                            dest="quiet",
                            action="store_true",
                            default=False,
                            help="Show no information at all")
        self.verbosity = Option("-v", "--verbose",
                                dest="verbosity",
                                action="count",
                                default=0,
                                help="Verbosity level (-v for verbose, -vv for advanced, -vvv for debug)")
        self.arch = Option("--arch",
                           dest="arch",
                           action="store",
                           choices={"amd64", "arm64"},
                           default=EnvInfo.arch,
                           help=f"Select image architecture for images not already installed "
                                f"(default, host's arch: [blue]{EnvInfo.arch}[/blue]). "
                                "An installed tag keeps its own architecture; uninstall it before switching.")
        self.offline_mode = Option("--offline",
                                   dest="offline_mode",
                                   action="store_true",
                                   help=f"Run exegol in offline mode, no request will be made on internet (default: [bright_black]Disabled[/bright_black])")
        self.accept_eula = Option("--accept-eula",
                                  action="store_true",
                                  dest="accept_eula",
                                  help="Accept the End-User License Agreement of Exegol")
        # TODO review non-interactive mode
        # self.interactive_mode = Option("--non-interactive",
        #                               dest="interactive_mode",
        #                               action="store_false",
        #                               help="[red](WIP)[/red] Prevents Exegol from interactively requesting information. "
        #                                    "If critical information is missing, an error will be raised.")

        # Main global group of argparse
        self.groupArgs = [
            GroupArg({"arg": self.verbosity, "required": False},
                     # {"arg": self.interactive_mode, "required": False},
                     {"arg": self.quiet, "required": False},
                     #{"arg": self.verify, "required": False},
                     {"arg": self.offline_mode, "required": False},
                     {"arg": self.accept_eula, "required": False},
                     {"arg": self.arch, "required": False},
                     title="[bright_blue]Global[/bright_blue] [blue]arguments[/blue]",
                     is_global=True)
        ]

    def __call__(self, *args, **kwargs):
        """This method is called by the main controller (ExegolController)
        to get the function, execute it and launch the action.
        This method must be overloaded in all child classes to ensure the correct execution of the thread"""
        logger.debug("The called command is : ", self.name)
        logger.debug("the object is", type(self).__name__)
        raise NotImplementedError

    def __repr__(self) -> str:
        """This overload allows to format the name of the object.
        Mainly used by developers to easily identify objects"""
        return self.name

    def populate(self, args: Namespace) -> None:
        """This method replaces the parsing objects (Option) with the result of the parsing"""
        for arg in vars(args).keys():
            # Check if the argument exist in the current class
            if arg in self.__dict__:
                # If so, overwrite it with the corresponding value after parsing
                self.__setattr__(arg, vars(args)[arg])

    def check_parameters(self) -> List[str]:
        """This method identifies the missing required parameters"""
        missingOption = []
        for groupArg in self.groupArgs:
            for option in groupArg.options:
                if option.get("required", False):
                    data = option.get("arg")
                    assert data is not None and type(data) is Option
                    if data.dest is not None and self.__dict__.get(data.dest) is None:
                        missingOption.append(data.dest)
        return missingOption

    def formatEpilog(self) -> str:
        epilog = "[blue]Examples:[/blue]" + os.linesep
        epilog += self._pre_usages + os.linesep
        keys_len = {}
        # Replace [.*] rich tag for line length count
        for k in self._usages.keys():
            keys_len[k] = richLen(k)
        max_key = max(keys_len.values())
        for k, v in self._usages.items():
            space = ' ' * (max_key - keys_len.get(k, 0) + 2)
            epilog += f"  {k}:{space}[i]{v}[/i]{os.linesep}"
        epilog += self._post_usages + os.linesep
        return epilog
