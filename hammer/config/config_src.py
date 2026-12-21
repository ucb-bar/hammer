#  Build the configuration database from a series of JSON config files.
#  Dumps the output in JSON format to standard output.
#  See README.config for more details.
#
#  See LICENSE for licence details.

# pylint: disable=invalid-name
import importlib.resources
import json
import numbers
import os
import re
from pathlib import Path
from decimal import Decimal
from enum import Enum
from importlib import resources
from functools import lru_cache, reduce
from typing import (Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, NamedTuple, Optional,
                    Set, Tuple, Union)

from hammer.logging import HammerVLSILogging, HammerVLSILoggingContext
from hammer.utils import add_dicts, deepdict, topological_sort

from .yaml2json import load_yaml  # grumble grumble

class StageNode():
    def __init__(self, name, tag, next = [], prev = []):
        self.name = name
        self.tag = tag
        self.next = next
        self.prev = prev

class StageGraph():
    def __init__(self):
        self.sim_rtl = StageNode("sim_rtl", "sim")
        self.power_rtl = StageNode("power_rtl", "power", prev = [self.sim_rtl])

        self.syn = StageNode("syn", "synthesis")
        self.sim_syn = StageNode("sim_syn", "sim")
        self.power_syn = StageNode("power_syn", "power", prev = [self.syn, self.sim_syn])
        self.timing_syn = StageNode("timing_syn", "timing", prev = [self.syn])
        self.formal_syn = StageNode("formal_syn", "formal", prev = [self.syn])
        
        self.par = StageNode("par", "par", prev = [self.syn])
        self.sim_par = StageNode("sim_par", "sim")
        self.power_par = StageNode("power_par", "power", prev = [self.par, self.sim_par])
        self.formal_par = StageNode("formal_par", "formal", prev = [self.par])
        self.timing_par = StageNode("timing_par", "timing", prev = [self.par])
        self.drc = StageNode("drc", "drc", prev = [self.par])
        self.lvs = StageNode("lvs", "lvs", prev = [self.par])

        self.sim_rtl.next = [self.power_rtl]
        self.power_rtl.next = []

        self.syn.next = [self.par, self.sim_syn, self.power_syn, self.timing_syn, self.formal_syn]
        self.sim_syn.next = [self.power_syn]
        self.power_syn.next = []
        self.timing_syn.next = []
        self.formal_syn.next = []
        
        self.par.next = [self.power_par, self.sim_par, self.formal_par, self.timing_par, self.drc, self.lvs]
        self.sim_par.next = [self.power_par]
        self.power_par.next = []
        self.formal_par.next = []
        self.timing_par.next = []
        self.drc.next = []
        self.lvs.next = []

        self.stageList = [self.sim_rtl, self.power_rtl, self.syn, self.sim_syn, self.power_syn,
                     self.timing_syn, self.formal_syn, self.par, self.sim_par, self.power_par,
                     self.formal_par, self.timing_par, self.drc, self.lvs]
                     
        self.stageTagTuple = ("synthesis", "sim", "par", "drc", "lvs", "power", "pcb", "formal", "timing")

        self.stageDict = {stage.name : stage for stage in self.stageList}

        
    


# A helper class that writes Decimals as strings
# TODO(ucb-bar/hammer#378) get rid of this and serialize units
class HammerJSONEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, Decimal):
            # from https://stackoverflow.com/questions/1960516/python-json-serialize-a-decimal-object
            return float(o)
        return super(HammerJSONEncoder, self).default(o)

# Special key used for meta directives which require config paths like prependlocal.
_CONFIG_PATH_KEY = "_config_path"

# Special key used to keep track of the next available integer suffix to avoid
# duplicate keys.
_NEXT_FREE_INDEX_KEY = "_next_free_index"


def _get_next_free_index(d: dict) -> int:
    """
    Get the next free index in the given dictionary.
    Side effect: increments the next free index stored in the dictionary by 1.
    If the key does not exist, create it and set it to 2, and return 1.
    :param d: Dictionary to find the next free index in.
    :return: Next free index.
    """
    if _NEXT_FREE_INDEX_KEY not in d:
        d[_NEXT_FREE_INDEX_KEY] = 1
    next_index = int(d[_NEXT_FREE_INDEX_KEY])
    d[_NEXT_FREE_INDEX_KEY] = next_index + 1
    return next_index



# Represents a meta directive in the Hammer configuration system.
class MetaDirective(NamedTuple('MetaDirective', [
    # Action which executes/implements this meta directive.
    # config_dict is the base dictionary
    # key is the key of the meta directive
    # value is the value of that key
    # params contains miscellaneous parameters required to execute meta directives.
    # def action(config_dict: dict, key: str, value: Any, params: MetaDirectiveParams) -> None:
    #     ...
    ('action', Callable[[dict, str, Any], None]),
    # Function which takes in the key and value for a meta directive and
    # returns a list of settings it depends on.
    # e.g. for subst, a value of "${a}${b}" would return
    # ['a', 'b'].
    # def target_settings(key: str, value: Any) -> List[str]:
    #     ...
    ('target_settings', Callable[[str, Any], List[str]]),
    # Function which takes in the key and value for a meta directive and
    # changes its value so that any reference to a particular target key
    # is changed to another.
    # It returns a tuple of (new value, new meta type).
    # The target_key must be one of the keys in target_settings.
    # Returns None if the target_key was not found or could not be replaced.
    # def rename_target(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[Tuple[Any, str]]:
    #     ...
    ('rename_target', Callable[[str, Any, str, str], Optional[Tuple[Any, str]]])
])):
    __slots__ = ()


def deepsubst_cwd(config_dict: dict, path: str) -> str:
    """
    Prepend the current working directory (of the hammer runtime) to the beginning of the
    specified path.

    :param config_dict: The original config dict (not used by this method).
    :param path: The string path to which the CWD is to be prepended.
    :return: The path with CWD prepended.
    """
    # os.path.join handles the case where path is absolute
    # "If a component is an absolute path, all previous components are thrown away and joining continues from the absolute path component."
    return os.path.join(os.getcwd(), path)

def deepsubst_local(config_dict: dict, path: str) -> str:
    """
    Prepend the directory containing the config file containing this setting to the
    beginning of the specified path.

    :param config_dict: The original config dict.
    :param path: The string path to which the local path is to be prepended.
    :return: The path with local path of the config prepended.
    """
    # os.path.join handles the case where path is absolute
    # "If a component is an absolute path, all previous components are thrown away and joining continues from the absolute path component."
    return os.path.join(config_dict[_CONFIG_PATH_KEY], path)

def deepsubst_transclude(config_dict: dict, path: str) -> str:
    """
    Load the path given as the new value of this key

    :param config_dict: The original config dict (not used by this method).
    :param path: The string path to the file to be included
    :return: The contents of the file at path
    """
    with open(path, "r", encoding="utf-8") as f:
        file_contents = str(f.read())
    return file_contents

DeepSubstMetaDirectives = {
    "cwd": deepsubst_cwd,
    "local": deepsubst_local,
    "transclude": deepsubst_transclude
}  # type: Dict[str, Callable[[Dict, str], str]]


@lru_cache(maxsize=2)
def get_meta_directives() -> Dict[str, MetaDirective]:
    """
    Get all meta directives available.
    :return: Meta directives indexed by action (e.g. "subst").
    """
    directives = {}  # type: Dict[str, MetaDirective]

    # Helper functions to implement each meta directive.
    def append_action(config_dict: dict, key: str, value: Any) -> None:
        if key not in config_dict:
            config_dict[key] = []

        if not isinstance(config_dict[key], list):
            raise ValueError(f"Trying to append to non-list setting {key}")
        if not isinstance(value, list):
            raise ValueError(f"Trying to append to list {key} with non-list {value}")
        config_dict[key] = config_dict[key] + value

    def append_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[Tuple[Any, str]]:
        return [replacement_setting, value], "crossappend"

    # append depends only on itself
    directives['append'] = MetaDirective(action=append_action,
                                         target_settings=lambda key, value: [key],
                                         rename_target=append_rename)

    def crossappend_decode(value: Any) -> Tuple[str, list]:
        assert isinstance(value, list), "crossappend takes a list of two elements"
        assert len(value) == 2, "crossappend takes a list of two elements"
        target_setting = value[0]  # type: str
        append_value = value[1]  # type: list
        assert isinstance(target_setting, str), "crossappend target setting must be a string"
        assert isinstance(append_value, list), "crossappend must append a list"
        return target_setting, append_value

    # crossappend takes a list that has two elements.
    # The first is the target list (the list to append to), and the second is
    # a list to append to the target list.
    # e.g. if base has ["1"] and crossappend has ["base", ["2", "3"]], then
    # the result will be ["1", "2", "3"].
    def crossappend_action(config_dict: dict, key: str, value: Any) -> None:
        target_setting, append_value = crossappend_decode(value)
        config_dict[key] = config_dict[target_setting] + append_value

    def crossappend_targets(key: str, value: Any) -> List[str]:
        target_setting, append_value = crossappend_decode(value)
        return [target_setting]

    def crossappend_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        crossappend_target, append_value = crossappend_decode(value)
        return [replacement_setting if crossappend_target == target_setting else crossappend_target,
                append_value], "crossappend"

    directives['crossappend'] = MetaDirective(action=crossappend_action,
                                              target_settings=crossappend_targets,
                                              rename_target=crossappend_rename)

    def crossappendref_decode(value: Any) -> Tuple[str, str]:
        assert isinstance(value, list), "crossappendref takes a list of two elements"
        assert len(value) == 2, "crossappendref takes a list of two elements"
        target_key = value[0]  # type: str
        append_key = value[1]  # type: str
        assert isinstance(target_key, str), "crossappendref target setting must be a string"
        assert isinstance(append_key, str), "crossappend append list setting must be a string"
        return target_key, append_key

    # crossappendref takes a list that has two elements.
    # The first is the target list (the list to append to), and the second is
    # a setting that contains a list to append.
    # e.g. if base has ["1"], app has ["2", "3"], and crossappend has ["base", "app"], the result
    # is ["1", "2", "3"].
    def crossappendref_action(config_dict: dict, key: str, value: Any) -> None:
        target_setting, append_setting = crossappendref_decode(value)
        config_dict[key] = config_dict[target_setting] + config_dict[append_setting]

    def crossappendref_targets(key: str, value: Any) -> List[str]:
        target_setting, append_setting = crossappendref_decode(value)
        return [target_setting, append_setting]

    def crossappendref_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        target, append = crossappendref_decode(value)

        def replace_if_target_setting(setting: str) -> str:
            """Helper function to replace the given setting with the
            replacement if it is equal to target_setting."""
            return replacement_setting if setting == target_setting else setting

        return [replace_if_target_setting(target),
                replace_if_target_setting(append)], "crossappendref"

    directives['crossappendref'] = MetaDirective(action=crossappendref_action,
                                                 target_settings=crossappendref_targets,
                                                 rename_target=crossappendref_rename)

    def prepend_action(config_dict: dict, key: str, value: Any) -> None:
        if key not in config_dict:
            config_dict[key] = []

        if not isinstance(config_dict[key], list):
            raise ValueError(f"Trying to prepend to non-list setting {key}")
        if not isinstance(value, list):
            raise ValueError(f"Trying to prepend to list {key} with non-list {value}")
        config_dict[key] = value + config_dict[key]

    def prepend_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[Tuple[Any, str]]:
        return [replacement_setting, value], "crossprepend"

    # prepend depends only on itself
    directives['prepend'] = MetaDirective(action=prepend_action,
                                         target_settings=lambda key, value: [key],
                                         rename_target=prepend_rename)

    def crossprepend_decode(value: Any) -> Tuple[str, list]:
        assert isinstance(value, list), "crossprepend takes a list of two elements"
        assert len(value) == 2, "crossprepend takes a list of two elements"
        target_setting = value[0]  # type: str
        prepend_value = value[1]  # type: list
        assert isinstance(target_setting, str), "crossprepend target setting must be a string"
        assert isinstance(prepend_value, list), "crossprepend must prepend a list"
        return target_setting, prepend_value

    # crossprepend takes a list that has two elements.
    # The first is the target list (the list to prepend to), and the second is
    # a list to prepend to the target list.
    # e.g. if base has ["1"] and crossprepend has ["base", ["2", "3"]], then
    # the result will be ["2", "3", "1"].
    def crossprepend_action(config_dict: dict, key: str, value: Any) -> None:
        target_setting, prepend_value = crossprepend_decode(value)
        config_dict[key] = prepend_value + config_dict[target_setting]

    def crossprepend_targets(key: str, value: Any) -> List[str]:
        target_setting, prepend_value = crossprepend_decode(value)
        return [target_setting]

    def crossprepend_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        crossprepend_target, prepend_value = crossprepend_decode(value)
        return [replacement_setting if crossprepend_target == target_setting else crossprepend_target,
                prepend_value], "crossprepend"

    directives['crossprepend'] = MetaDirective(action=crossprepend_action,
                                              target_settings=crossprepend_targets,
                                              rename_target=crossprepend_rename)

    def crossprependref_decode(value: Any) -> Tuple[str, str]:
        assert isinstance(value, list), "crossprependref takes a list of two elements"
        assert len(value) == 2, "crossprependref takes a list of two elements"
        target_key = value[0]  # type: str
        prepend_key = value[1]  # type: str
        assert isinstance(target_key, str), "crossprependref target setting must be a string"
        assert isinstance(prepend_key, str), "crossprepend prepend list setting must be a string"
        return target_key, prepend_key

    # crossprependref takes a list that has two elements.
    # The first is the target list (the list to prepend to), and the second is
    # a setting that contains a list to prepend.
    # e.g. if base has ["1"], app has ["2", "3"], and crossprepend has ["base", "app"], the result
    # is ["2", "3", "1"].
    def crossprependref_action(config_dict: dict, key: str, value: Any) -> None:
        target_setting, prepend_setting = crossprependref_decode(value)
        config_dict[key] = config_dict[prepend_setting] + config_dict[target_setting]

    def crossprependref_targets(key: str, value: Any) -> List[str]:
        target_setting, prepend_setting = crossprependref_decode(value)
        return [target_setting, prepend_setting]

    def crossprependref_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        target, prepend = crossprependref_decode(value)

        def replace_if_target_setting(setting: str) -> str:
            """Helper function to replace the given setting with the
            replacement if it is equal to target_setting."""
            return replacement_setting if setting == target_setting else setting

        return [replace_if_target_setting(target),
                replace_if_target_setting(prepend)], "crossprependref"

    directives['crossprependref'] = MetaDirective(action=crossprependref_action,
                                                 target_settings=crossprependref_targets,
                                                 rename_target=crossprependref_rename)

    def subst_str(input_str: str, replacement_func: Callable[[str], str]) -> str:
        """Substitute ${...}"""
        return re.sub(__VARIABLE_EXPANSION_REGEX, lambda x: replacement_func(x.group(1)), input_str)

    def subst_action(config_dict: dict, key: str, value: Any) -> None:
        def perform_subst(value: Union[str, List[str]]) -> Union[str, List[str]]:
            """
            Perform substitutions for the given value.
            If value is a string, perform substitutions in the string. If value is a list, then perform substitutions
            in every string in the list.
            :param value: String or list
            :return: String or list but with everything substituted.
            """
            newval = ""  # type: Union[str, List[str]]

            if isinstance(value, list):
                newval = list(map(lambda input_str: subst_str(input_str, lambda key: config_dict[key]), value))
            else:
                newval = subst_str(value, lambda key: config_dict[key])
            return newval

        config_dict[key] = perform_subst(value)

    def subst_targets(key: str, value: Any) -> List[str]:
        # subst can operate on either a string or a list

        # subst_strings is e.g. ["${a} 1", "${b} 2"]
        subst_strings = []  # type: List[str]
        if isinstance(value, str):
            subst_strings.append(value)
        elif isinstance(value, list):
            for i in value:
                assert isinstance(i, str)
            subst_strings = value
        else:
            raise ValueError(f"subst must operate on a str or List[str]; got {value} instead")

        output_vars = []  # type: List[str]

        for subst_value in subst_strings:
            matches = re.finditer(__VARIABLE_EXPANSION_REGEX, subst_value, re.DOTALL)
            for match in matches:
                output_vars.append(match.group(1))

        return output_vars

    def subst_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[Tuple[Any, str]]:
        assert isinstance(value, str)

        if target_setting not in subst_targets(key, value):
            return None

        new_value = subst_str(value, lambda key: "${" + replacement_setting + "}" if key == target_setting else key)
        return new_value, "subst"

    directives['subst'] = MetaDirective(action=subst_action,
                                        target_settings=subst_targets,
                                        rename_target=subst_rename)

    def crossref_check_and_cast(k: Any) -> str:
        if not isinstance(k, str):
            raise ValueError("crossref (if used with lists) can only be used only with lists of strings")
        return k

    def crossref_action(config_dict: dict, key: str, value: Any) -> None:
        """
        Copy the contents of the referenced key for use as this key's value.
        If the reference is a list, then apply the crossref for each element
        of the list.
        """
        if isinstance(value, str):
            config_dict[key] = config_dict[value]
        elif isinstance(value, list):
            def check_and_get(k: Any) -> Any:
                return config_dict[crossref_check_and_cast(k)]

            config_dict[key] = list(map(check_and_get, value))
        elif isinstance(value, numbers.Number):
            # bools are instances of numbers.Number for some weird reason
            raise ValueError("crossref cannot be used with numbers and bools")
        else:
            raise NotImplementedError("crossref not implemented on other types yet")

    def crossref_targets(key: str, value: Any) -> List[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return list(map(crossref_check_and_cast, value))
        if isinstance(value, numbers.Number):
            # bools are instances of numbers.Number for some weird reason
            raise ValueError("crossref cannot be used with numbers and bools")
        raise NotImplementedError("crossref not implemented on other types yet")

    def crossref_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        def change_if_target(x: str) -> str:
            if x == target_setting:
                return replacement_setting
            return x

        if isinstance(value, str):
            return [change_if_target(value)], "crossref"
        if isinstance(value, list):
            return list(map(change_if_target, map(crossref_check_and_cast, value))), "crossref"
        if isinstance(value, numbers.Number):
            # bools are instances of numbers.Number for some weird reason
            raise ValueError("crossref cannot be used with numbers and bools")
        raise NotImplementedError("crossref not implemented on other types yet")

    directives['crossref'] = MetaDirective(action=crossref_action,
                                           target_settings=crossref_targets,
                                           rename_target=crossref_rename)

    def transclude_action(config_dict: dict, key: str, value: Any) -> None:
        """Transclude the contents of the file pointed to by value."""
        assert isinstance(value, str), "Path to file for transclusion must be a string"
        with open(value, "r") as f:
            file_contents = str(f.read())
        config_dict[key] = file_contents

    def transclude_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        # This meta directive doesn't depend on any settings
        return value, "transclude"

    # transclude depends on external files, not other settings.
    directives['transclude'] = MetaDirective(action=transclude_action,
                                             target_settings=lambda key, value: [],
                                             rename_target=transclude_rename)

    def json2list_action(config_dict: dict, key: str, value: Any) -> None:
        """Turn the value of the key (JSON list) into a list."""
        assert isinstance(value, str), "json2list requires a JSON string that is a list"
        parsed = json.loads(value)
        assert isinstance(parsed, list), "json2list requires a JSON string that is a list"
        config_dict[key] = parsed

    def json2list_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        # This meta directive doesn't depend on any settings
        return value, "json2list"

    # json2list does not depend on anything
    directives['json2list'] = MetaDirective(action=json2list_action,
                                            target_settings=lambda key, value: [],
                                            rename_target=json2list_rename)

    def prependlocal_action(config_dict: dict, key: str, value: Any) -> None:
        """Prepend the local path of the config dict."""
        if isinstance(value, list):
            new_values = []
            for v in value:
                new_values.append(os.path.join(config_dict[_CONFIG_PATH_KEY], str(v)))
            config_dict[key] = new_values
        else:
            config_dict[key] = os.path.join(config_dict[_CONFIG_PATH_KEY], str(value))

    def prependlocal_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[
        Tuple[Any, str]]:
        # This metal directive doesn't depend on any settings
        return value, "prependlocal"

    directives['prependlocal'] = MetaDirective(action=prependlocal_action,
                                               target_settings=lambda key, value: [],
                                               rename_target=prependlocal_rename)

    def deepsubst_action(config_dict: dict, key: str, value: Any) -> None:
        """
        Perform a deep substitution on the value provided. This will replace any variables that occur in strings
        of the form ${...} and will also do a special meta replacement on keys which end in _deepsubst_meta.
        """
        def do_subst(oldval: Any) -> Any:
            if isinstance(oldval, str):
                # This is just regular subst
                return subst_str(oldval, lambda key: config_dict[key])
            if isinstance(oldval, list):
                return list(map(do_subst, oldval))
            if isinstance(oldval, dict):
                # We need to check for _deepsubst_meta here
                newval = {}  # type: Dict
                for k, v in oldval.items():
                    if isinstance(k, str):
                        if k.endswith("_deepsubst_meta"):
                            base = k.replace("_deepsubst_meta", "")
                            if base not in oldval:
                                raise ValueError(f"Deepsubst meta key provided, but there is no matching base key: {k}")
                            # Note that we don't add the meta back to newval.
                        else:
                            meta_key = f"{k}_deepsubst_meta"
                            if meta_key in oldval:
                                # Do the deepsubst_meta, whatever it is.
                                meta = oldval[meta_key]
                                if meta in DeepSubstMetaDirectives:
                                    if isinstance(v, str):
                                        newval[k] = DeepSubstMetaDirectives[meta](config_dict, v)
                                    else:
                                        raise ValueError(f"Deepsubst metas not supported on non-string values: {v}")
                                else:
                                    err_keys = ", ".join(DeepSubstMetaDirectives.keys())
                                    raise ValueError(f"Unknown deepsubst_meta type: {meta}. Valid options are [{err_keys}].")
                            else:
                                newval[k] = do_subst(v)
                    else:
                        # k is not an instance of a string.
                        # Will this ever happen? It's possible you could have {1: "foo"}...
                        newval[k] = do_subst(v)
                return newval
            return oldval

        config_dict[key] = do_subst(value)

    def deepsubst_targets(key: str, value: Any) -> List[str]:
        """
        Look for all substitution targets (${...}) in value and return a list of the targets found.
        """
        if isinstance(value, str):
            # This is just regular subst
            return subst_targets(key, value)
        if isinstance(value, (dict, list)):
            # Recursively find all strings
            def find_strings(x: Union[List, Dict]) -> List[str]:
                iterator = x  # type: Iterable[Any]
                if isinstance(x, dict):
                    iterator = x.values()

                output = []  # type: List
                for item in iterator:
                    if isinstance(item, str):
                        output.extend([s for s in subst_targets(key, item) if s not in output])
                    elif isinstance(item, list) or isinstance(item, dict):
                        output.extend([s for s in find_strings(item) if s not in output])
                return output

            return find_strings(value)
        raise ValueError(f"deepsubst cannot be used with this type: {value}")

    def deepsubst_rename(key: str, value: Any, target_setting: str, replacement_setting: str) -> Optional[Tuple[Any, str]]:
        """
        Not implemented.
        """
        raise NotImplementedError("Deepsubst does not support rename")

    directives['deepsubst'] = MetaDirective(action=deepsubst_action,
                                            target_settings=deepsubst_targets,
                                            rename_target=deepsubst_rename)

    return directives


def unpack(config_dict: dict, prefix: str = "") -> dict:
    """
    Unpack the given config_dict, flattening key names recursively.
    >>> p = unpack({"one": 1, "two": 2}, prefix="snack")
    >>> p == {'snack.one': 1, 'snack.two': 2}
    True
    >>> p = unpack({"a": {"foo": 1, "bar": 2}})
    >>> p == {'a.foo': 1, 'a.bar': 2}
    True
    >>> p = unpack({"a.b": {"foo": 1, "bar": 2}})
    >>> p == {"a.b.foo": 1, "a.b.bar": 2}
    True
    >>> p = unpack({
    ...     "a": {
    ...         "foo": 1,
    ...         "bar": 2
    ...     },
    ...     "b": {
    ...         "baz": 3,
    ...         "boom": {"rocket": "chip", "hwacha": "vector"}
    ...     },
    ... })
    >>> p == {"a.foo": 1, "a.bar": 2, "b.baz": 3, "b.boom.rocket": "chip",
    ...     "b.boom.hwacha": "vector"}
    True
    """
    # We don't want an extra "." in the beginning.
    real_prefix = "" if prefix == "" else prefix + "."
    output_dict = {}
    for key, value in config_dict.items():
        if isinstance(value, dict):
            output_dict.update(unpack(value, real_prefix + key))
        else:
            output_dict[real_prefix + key] = value
    return output_dict


def reverse_unpack(input_dict: dict) -> dict:
    """
    Reverse the effects of unpack(). Mainly useful for testing purposes.
    >>> p = reverse_unpack({"a.b": 1})
    >>> p == {"a": {"b": 1}}
    True
    :param input: Unpacked input_dict dictionary
    :return: Packed equivalent of input_dict
    """
    output_dict = {}  # type: Dict[str, Any]

    def get_subdict(parts: List[str], current_root: dict) -> dict:
        if len(parts) == 0:
            return current_root
        if parts[0] not in current_root:
            current_root[parts[0]] = {}
        return get_subdict(parts[1:], current_root[parts[0]])

    for key, value in input_dict.items():
        key_parts = key.split(".")
        if len(key_parts) >= 1:
            containing_dict = get_subdict(key_parts[:-1], output_dict)
        else:
            assert False, "Cannot have blank key"
        containing_dict[key_parts[-1]] = value
    return output_dict


__VARIABLE_EXPANSION_REGEX = r'\${([a-zA-Z_\-\d.]+)}'


def update_and_expand_meta(config_dict: dict, meta_dict: dict) -> dict:
    """
    Expand the meta directives for the given config dict and return a new
    dictionary containing the updated settings with respect to the base config_dict.

    :param config_dict: Base config.
    :param meta_dict: Dictionary with potentially new meta directives.
    :return: New dictionary with meta_dict updating config_dict.
    """
    assert isinstance(config_dict, dict)
    assert isinstance(meta_dict, dict)

    newdict = deepdict(config_dict)

    # Find meta directives.
    meta_dict = deepdict(meta_dict)  # create a copy so we can remove items.
    meta_dict_keys = list(meta_dict.keys())
    meta_keys = filter(lambda k: k.endswith("_meta"), meta_dict_keys)

    # Update current config path to match meta dict's (used by prependlocal/deepsubst_local)
    if _CONFIG_PATH_KEY in meta_dict_keys:
        newdict[_CONFIG_PATH_KEY] = meta_dict[_CONFIG_PATH_KEY]

    # Deal with meta directives.
    meta_len = len("_meta")
    for meta_key in meta_keys:
        setting = meta_key[:-meta_len]
        meta_type_from_dict = meta_dict[meta_key]  # type: Union[str, List[str]]
        meta_directives = []  # type: List[str]
        if isinstance(meta_type_from_dict, str):
            meta_directives = [meta_type_from_dict]
        else:
            if not isinstance(meta_type_from_dict, list):
                raise ValueError("A meta directive must either be a string or a list of strings")
            meta_directives = meta_type_from_dict

        # Process each meta type in order. Each one leaves its result in newdict[setting], so put the base value
        # back before the next: append and the like must add to the base, not to the result so far.
        has_base = setting in newdict
        base = newdict.get(setting)
        seen_lazy = False  # type: bool
        for meta_type in meta_directives:
            if not isinstance(meta_type, str):
                raise TypeError("meta_type was not a string: " + repr(meta_type))

            if has_base:
                newdict[setting] = base
            else:
                newdict.pop(setting, None)

            # If it's a lazy meta, skip it for now since they are lazily
            # processed at the very end.
            if meta_type.startswith("dynamic"):
                raise ValueError(
                    f"Found meta type {meta_type}. "
                    "Dynamic meta directives were renamed to lazy meta directives after issue #134. "
                    "Please change your metas from dynamic* to lazy*")
            if meta_type.startswith("lazy"):
                lazy_base_meta_type = meta_type[len("lazy"):]

                if lazy_base_meta_type not in get_meta_directives():
                    raise ValueError(f"The type of lazy meta variable {meta_key} is not supported ({meta_type})" % (meta_key, meta_type))

                if seen_lazy:
                    raise ValueError("Multiple lazy directives in a single directive array not supported yet")
                seen_lazy = True

                update_dict = {}  # type: dict

                # Check if this lazy meta references itself by checking if any of its targets is itself.
                targets = get_meta_directives()[lazy_base_meta_type].target_settings(setting, meta_dict[setting])
                if len(list(filter(lambda x: x == setting, targets))) > 0:
                    # If it does, rename this lazy meta to reference a new base.
                    # e.g. if a (dict 2) -> a (dict 1), rename "a (dict 1)" to a_1.
                    next_index = _get_next_free_index(newdict)
                    new_base_setting = f"{setting}_{next_index}"
                    new_value_meta = get_meta_directives()[lazy_base_meta_type].rename_target(setting,
                                                                                              meta_dict[setting],
                                                                                              setting,
                                                                                              new_base_setting)  # type: Optional[Tuple[Any, str]]
                    if new_value_meta is None:
                        raise ValueError(
                            f"Failed to rename lazy setting which depends on itself ({setting})")
                    new_value, new_meta = new_value_meta

                    # Rename base setting to new_base_setting, and add the new setting.
                    update_dict.update({
                        new_base_setting: newdict[setting],
                        setting: new_value,
                        setting + "_meta": "lazy" + new_meta  # these are lazy metas
                    })
                    if setting + "_meta" in newdict:
                        update_dict.update({
                            new_base_setting + "_meta": newdict[setting + "_meta"]
                        })
                else:
                    # Store it into newdict and skip processing now.
                    update_dict.update({
                        setting: meta_dict[setting],
                        setting + "_meta": meta_type
                    })
                newdict.update(update_dict)
                continue
            if seen_lazy:
                raise ValueError("Cannot use a non-lazy meta directive after a lazy one")

            try:
                meta_func = get_meta_directives()[meta_type].action
            except KeyError as exc:
                raise ValueError(f"The type of meta variable {meta_key} is not supported ({meta_type})") from exc
            meta_func(newdict, setting, meta_dict[setting])
            # Update meta_dict if there are multiple meta directives.
            meta_dict[setting] = newdict[setting]

        del meta_dict[meta_key]
        del meta_dict[setting]

    newdict.update(deepdict(meta_dict))  # Update everything else.
    return newdict


def relative_paths(db_dict: dict, hammer_dir: str) -> dict:
    """Replace path values prefixed by hammer_dir with $(hammer_dir) token and record vlsi.hammer_dir."""
    def _rel(v: str) -> str:
        return "$(hammer_dir)" + v[len(hammer_dir):] if v.startswith(hammer_dir) else v
    result: dict = {"vlsi.hammer_dir": hammer_dir}
    for key, value in db_dict.items():
        if key == "vlsi.hammer_dir":
            continue
        elif isinstance(value, str):
            result[key] = _rel(value)
        elif isinstance(value, list):
            result[key] = [_rel(v) if isinstance(v, str) else v for v in value]
        else:
            result[key] = value
    return result


def expand_paths(db_dict: dict, hammer_dir: str) -> dict:
    """Expand $(hammer_dir) tokens back to the absolute hammer_dir."""
    def _exp(v: str) -> str:
        return v.replace("$(hammer_dir)", hammer_dir)
    result: dict = {}
    for key, value in db_dict.items():
        if isinstance(value, str):
            result[key] = _exp(value)
        elif isinstance(value, list):
            result[key] = [_exp(v) if isinstance(v, str) else v for v in value]
        else:
            result[key] = value
    return result


# The flow's stages that can be given their own config files with vlsi.core.stage_configs.<stage>.
# Each is a task of the generated DAG.
STAGE_CONFIG_STAGES = (
    "sim_rtl", "power_rtl",
    "syn", "syn_to_sim", "sim_syn", "syn_to_power", "power_syn",
    "syn_to_formal", "formal_syn", "syn_to_timing", "timing_syn",
    "syn_to_par", "par", "par_to_sim", "sim_par", "par_to_power", "power_par",
    "par_to_formal", "formal_par", "par_to_timing", "timing_par",
    "par_to_drc", "drc", "par_to_lvs", "lvs",
)


# SledgeHammer keys that choose how a stage runs (caching, resume, error scan,
# where its DAG goes), never what it produces: they stay out of the dependency
# check and the PD cache key, so setting one never reruns or re-keys a stage.
RUN_CONTROL_KEYS = frozenset({
    "vlsi.pd_cache.enabled", "vlsi.pd_cache.ledger_enabled", "vlsi.pd_cache.project",
    "vlsi.substep_resume.enabled", "vlsi.substep_resume.db_checkpoints",
    "vlsi.error_scan.enabled", "vlsi.error_scan.ignore", "vlsi.error_scan.fail_on",
    "vlsi.core.airflow_dags_folder", "vlsi.core.airflow_dag_id",
    "vlsi.core.airflow_edge", "vlsi.core.airflow_queue",
    # Which generator writes the build file (make, a DAG, or legacy hammer) never changes what a
    # stage produces; a partner's pulled build sets it differently from the owner's.
    "vlsi.core.build_system",
    # Which test programs run on a compiled simulator never changes what compiling it produces.
    "sim.tests.suites", "sim.tests.run_prefix", "sim.tests.run_flags", "sim.tests.output_dir",
}) | frozenset(f"vlsi.core.stage_configs.{stage}" for stage in STAGE_CONFIG_STAGES)


def run_control_keys(db: Mapping[str, Any]) -> FrozenSet[str]:
    """RUN_CONTROL_KEYS, every <namespace>.submit.* key, and the keys a <namespace>.submit.settings names, found by
    their equal non-empty list value since a resolved config keeps no crossref names."""
    submit = {k for k in db if len(k.split(".")) > 2 and k.split(".")[1] == "submit"}
    settings = [db[k] for k in submit if k.endswith(".submit.settings") and isinstance(db[k], list) and db[k]]
    named = {k for k, v in db.items() if isinstance(v, list) and v and v in settings}
    return RUN_CONTROL_KEYS | submit | named


class HammerDatabase:
    """
    Define a database which is composed of a set of overridable configs.
    We need something like this in order to e.g. bind technology afterwards, since we never want technology to override project.
    If we just did an .update() with the technology config, we'd possibly lose the previously-bound project config.

    Terminology:
    - setting: a single key-value pair e.g. "vlsi.core.technology" -> "footech"
    - config: a single concrete dictionary of settings.
    - database: a collection of configs with a specific override hierarchy.

    Order of precedence (in increasing order):
    - builtins
    - core
    - tools
    - technology
    - environment
    - project
    - runtime (settings lazyally updated during the run a hammer run)
    """

    def __init__(self) -> None:
        self.builtins = []  # type: List[dict]
        self.core = []  # type: List[dict]
        self.tools = []  # type: List[dict]
        self.technology = []  # type: List[dict]
        self.environment = []  # type: List[dict]
        self.project = []  # type: List[dict]
        self._runtime = {}  # type: Dict[str, Any]

        self.__config_cache = {}  # type: dict
        self.__config_cache_dirty = False  # type: bool

        self.__config_types = {}  # type: dict

        self.defaults = {}  # type: dict

        self.logger = HammerVLSILogging().context()  # type: HammerVLSILoggingContext

        self.stageGraph = StageGraph()

        self._pending_master_db: Optional[Tuple[Path, str]] = None

        self._hammer_dir: Optional[str] = None

    @property
    def runtime(self) -> List[dict]:
        return [self._runtime]

    @staticmethod
    def internal_keys() -> List[str]:
        """Internal keys that shouldn't show up in any final config."""
        return [_CONFIG_PATH_KEY, _NEXT_FREE_INDEX_KEY]

    def get_config(self) -> dict:
        """
        Get the config of this database after all the overrides have been dealt with.
        """
        if self.__config_cache_dirty:
            self.__config_cache = combine_configs(
                [{}] + self.builtins + self.core + self.tools + self.technology + self.environment +
                self.project + self.runtime)
            self.__config_cache_dirty = False
        return self.__config_cache

    def get_project_config(self) -> dict:
        """
        Get the settings the project configs set, with their meta directives resolved, for saving to a file that a
        later stage loads as its project config.

        They resolve on top of the same configs as in get_config(), so they can refer or append to settings from the
        environment config or the defaults. Settings the project does not set are left out.
        """
        below = reduce(update_and_expand_meta,
                       self.builtins + self.core + self.tools + self.technology + self.environment, {})  # type: dict
        expanded = reduce(update_and_expand_meta, self.project, below)  # type: dict
        resolved = combine_configs([expanded])

        saved = {}  # type: dict
        for key in dict.fromkeys(key for config in self.project for key in config):
            if key not in resolved:
                continue  # A meta directive, or an internal key.
            directives = [config.get(key + "_meta", []) for config in self.project]
            if key + "_meta" in expanded and not any("lazy" in str(d) for d in directives):
                # The lazy directive comes from below, and the later stage loads it again. Save what it applies to,
                # so that it isn't applied twice.
                saved[key] = expanded[key]
            else:
                saved[key] = resolved[key]
        # Settings the project's own lazy directives made to hold the values they build on.
        saved.update({key: value for key, value in resolved.items() if key not in below and key not in saved})
        return saved

    @property
    def get_config_types(self) -> dict:
        """
        Get the types for the configuration of a database.
        """
        return self.__config_types

    def get_database_json(self) -> str:
        """Get the database (get_config) in JSON form as a string.
        """
        # The cls=HammerJSONEncoder enables writing Decimals
        return json.dumps(self.get_config(), cls=HammerJSONEncoder, sort_keys=True, indent=4, separators=(',', ': '))

    def get(self, key: str) -> Any:
        """Alias for get_setting()."""
        return self.get_setting(key)

    def get_suffix(self, key: str, suffix: str) -> Any:
        """Alias for get_setting_suffix()."""
        return self.get_setting_suffix(key, suffix)


    def __getitem__(self, key: str) -> Any:
        """Alias for get_setting()."""
        return self.get_setting(key)

    def __contains__(self, item: str) -> bool:
        """Alias for has_setting()."""
        return self.has_setting(item)

    def get_setting(self, key: str, nullvalue: Any = None, check_type: bool = True) -> Any:
        """
        Retrieve the given key.

        :param key: Desired key.
        :param nullvalue: Value to return out for nulls.
        :param check_type: Flag to enforce type checking
        :return: The given config
        """
        if key not in self.get_config():
            raise KeyError("Key " + key + " is missing")
        if key not in self.defaults:
            self.logger.warning(f"Key {key} does not have a default implementation")
        if check_type:
            self.check_setting(key)
        value = self.get_config()[key]
        return nullvalue if value is None else value

    def get_setting_suffix(self, key: str, suffix: str, nullvalue: Any = None, check_type: bool = True) -> Any:
        """
        Retrieve a key, first trying with a suffix but returning base if found.

        :param key: Desired key.
        :param suffix: Required suffix to search for.
        :param nullvalue: Value to return out for nulls.
        :param check_type: Flag to enforce type checking
        :return: The given config
        """
        default  = key
        override = default + "_" + suffix
        value = None
        try:
            value = self.get_config()[override]
        except:
            try:
                value = self.get_config()[default]
            except:
                raise KeyError(f"Both base key: {default} and overriden key: {override} are missing.")

        if default not in self.defaults:
            self.logger.warning(f"Base key: {default} does not have a default implementation")
        if check_type:
            self.check_setting(default)
        return nullvalue if value is None else value

    def set_setting(self, key: str, value: Any) -> None:
        """
        Set the given key. The setting will be placed into the runtime dictionary.

        :param key: Key
        :param value: Value for key
        """
        self._runtime[key] = value
        self.__config_cache_dirty = True

    def has_setting(self, key: str) -> bool:
        """
        Check if the given key exists in the database.

        :param key: Desired key.
        :return: True if the given setting exists.
        """
        return key in self.get_config()

    def get_setting_type(self, key: str, nullvalue: Any = None) -> Any:
        """
        Acquire the type of a given key.

        :param key: Desired key.
        :param nullvalue: Value to return for nulls.
        :return: Data type of key.
        """
        if key not in self.get_config_types:
            raise KeyError(f"Key type {key} is missing")
        value = self.get_config_types[key]
        return nullvalue if value is None else value

    def set_setting_type(self, key: str, value: Any) -> None:
        """
        Set the given key type.

        :param key: Key
        :param value: Value for key
        """
        self.__config_types[key] = value
        self.__config_cache_dirty = True

    def has_setting_type(self, key: str) -> bool:
        """
        Check if the given key type exists in the database.

        :param key: Desired key.
        :return: True if the given setting exists.
        """
        return key in self.get_config_types

    def check_setting(self, key: str, cfg: Optional[dict] = None) -> bool:
        """
        Checks a setting for correct typing.
        """
        # Ignore all builtins
        if any(key in unpack(builtin) for builtin in self.builtins):
            return True

        if cfg is None:
            cfg = self.get_config()
        if key not in self.get_config_types:
            #TODO: compile this at the beginning instead of emitting every instance
            #self.logger.warning(f"Key {key} is not associated with a type")
            return True
        try:
            exp_value_type = parse_setting_type(self.get_config_types[key])
        except ValueError as ve:
            raise ValueError(f'Key {key} has an invalid outer type: perhaps you have "List" instead of "list" or "Dict" instead of "dict"?') from ve

        value = cfg[key]
        if value is None and not exp_value_type.optional:
            raise TypeError(f"Key {key} is missing and non-optional")
        if value is None and exp_value_type.optional:
            return True

        if exp_value_type.primary == NamedType.ANY:
            return True
        value_type_primary = type(value).__name__
        if value_type_primary != exp_value_type.primary.value:
            raise TypeError(f"Expected primary type {exp_value_type.primary.value} for {key}, got type {value_type_primary}")

        if isinstance(value, list) and len(value) > 0:
            if exp_value_type.secondary == NamedType.ANY:
                return True
            contained_val = value[0]
            value_type_secondary = type(contained_val).__name__
            if value_type_secondary != exp_value_type.secondary.value:
                raise TypeError(f"Expected secondary type {exp_value_type.secondary.value} for {key}, got type {value_type_secondary}")

            if isinstance(contained_val, dict) and len(contained_val) > 0:
                k, v = list(contained_val.items())[0]
                k_type = type(k).__name__
                v_type = type(v).__name__
                if exp_value_type.tertiary_k != NamedType.ANY and k_type != exp_value_type.tertiary_k.value:
                    raise TypeError(f"Expected tertiary key type {exp_value_type.tertiary_k.value} for {key}, got type {k_type}")
                if exp_value_type.tertiary_v != NamedType.ANY and v_type != exp_value_type.tertiary_v.value:
                    raise TypeError(f"Expected tertiary value type {exp_value_type.tertiary_v.value} for {key}, got type {v_type}")
        return True

    def get_settings_from_dict(self, key_default_dict: Dict[str, Any], key_prefix: str = "", optional_keys: List[str] = []) -> Dict[str, str]:
        """
        Gets input values for multiple keys.
        :param key_default_dict: Specify a dictionary of requested keys and default values.
        :param key_prefix: Specify a prefix for the given keys.
        :optional_keys: Specify optional keys where if no setting is provided a default value of None will be provided.
        :return: A dictionary of keys and corresponding input values.
        """

        opt_dict={}
        for key, default_value in key_default_dict.items():
            try:
                if not key_prefix:
                    extracted_value = self.get_setting(f"{key}", default_value)
                else:
                    extracted_value = self.get_setting(f"{key_prefix}.{key}", default_value)
                opt_dict[key] = extracted_value
            except KeyError:
                if key not in optional_keys:
                    raise ValueError(f"Missing a mandatory requested key: {key_prefix}.{key}")
                else:
                    opt_dict[key] = None

        return opt_dict

    def update_core(self, core_config: List[dict], core_config_types: List[dict]) -> None:
        """
        Update the core config with the given core config.
        """
        self.core = core_config
        self.update_defaults(core_config)
        self.update_types(core_config_types, True)
        self.__config_cache_dirty = True

    def update_tools(self, tools_config: List[dict], tool_config_types: List[dict]) -> None:
        """
        Update the tools config with the given tools config.
        """
        self.tools = tools_config
        self.update_defaults(tools_config)
        self.update_types(tool_config_types, True)
        self.__config_cache_dirty = True

    def update_technology(self, technology_config: List[dict], technology_config_types: List[dict]) -> None:
        """
        Update the technology config with the given technology config.
        """
        self.technology = technology_config
        self.update_defaults(technology_config)
        self.update_types(technology_config_types, True)
        self.__config_cache_dirty = True

    def update_environment(self, environment_config: List[dict]) -> None:
        """
        Update the environment config with the given environment config.
        """
        self.environment = environment_config
        self.__config_cache_dirty = True

    def update_project(self, project_config: List[dict]) -> None:
        """
        Update the project config with the given project config.
        """
        self.project = project_config
        self.__config_cache_dirty = True

    def update_builtins(self, builtins_config: List[dict]) -> None:
        """
        Update the builtins config with the given builtins config.
        """
        self.builtins = builtins_config
        self.__config_cache_dirty = True

    def update_defaults(self, default_configs: List[dict]) -> None:
        """
        Update the default configs with the given config list.
        This dict gets updated with each additional defaults config file.
        """
        for c in default_configs:
            self.defaults = add_dicts(self.defaults, unpack(c))

    def update_types(self, config_types: List[dict], check_type: bool = True) -> None:
        """
        Update the types config with the given types config.
        """
        loaded_cfg = combine_configs(config_types)
        self.__config_types.update(loaded_cfg)
        if check_type:
            for k, v in loaded_cfg.items():
                if not self.has_setting(k):
                    self.logger.warning(f"Key {k} has a type {v} is not yet implemented")
                elif k != "_config_path":
                    self.check_setting(k)

    def export_to_json(self, filename: str = "database_export.json", section: str = "final") -> None:
        """
        Export database contents to a JSON file for easier inspection.

        :param filename: Output filename
        :param section: Which section to export ("all", "final", "core", etc.)
        """

        db_contents = self.get_database_json()
        with open(filename, 'w') as f:
            f.write(db_contents)
            f.close()

        print(f"Database exported to {filename}")
    
    def ordered(self, obj):
        if isinstance(obj, dict):
            return sorted((k, self.ordered(v)) for k, v in obj.items())
        if isinstance(obj, list):
            return sorted(self.ordered(x) for x in obj)
        else:
            return obj

    def stage_change_check(self, stage: str, filename: str = "master_database.json", force: bool = False,
                           config_json: Optional[str] = None) -> bool:
        """
        Compare old and new database jsons to see if change occurred in any prior or current stages.

        Recursively runs helper on tree structure. Called on leaf, recurse on parents (parents evaluate first)

        Returns true if change detected, false if none

        Automatically updates master database if change detected (unless override)

        :param filename: Output filename for master database json
        :param stage: Which stage's database is being checked
        :param force: Treat the stage as changed, so it reruns and marks every later stage
        :param config_json: Compare this database JSON instead of the current one, e.g. a snapshot taken before a tool loaded its defaults
        :return: true if change detected or forced, else false
        """

        # Load or initialize master DB
        master_path = Path(filename)
        master_db_contents: Optional[dict]
        try:
            text = master_path.read_text()
            if text.strip() == "":
                raise ValueError("master database file is empty")
            loaded = json.loads(text)
            master_db_contents = loaded if isinstance(loaded, dict) else None
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            master_db_contents = dict()

        affectedStages = set()
        stagePath = set()

        new_db_contents = json.loads(config_json if config_json is not None else self.get_database_json())
        # vlsi.builtins.* describe the config files given, not the design, and differ between syn's and par's inputs.
        _MASTER_DB_SKIP_KEYS = ({"vlsi.hammer_dir"} | run_control_keys(new_db_contents)
                                | run_control_keys(master_db_contents or {})
                                | {k for db in (new_db_contents, master_db_contents or {}) for k in db
                                   if k.startswith("vlsi.builtins.")})

        def curStageCheck(tag:str, stage:str):
            keyChangeFlag = False
            # affectedSettings = []
            for setting, value in new_db_contents.items():
                if setting in _MASTER_DB_SKIP_KEYS:
                    continue
                if(setting.startswith(tag + ".") and not (setting.startswith(tag + ".outputs"))):
                    if(setting not in master_db_contents):
                        keyChangeFlag = True
                        print(str(setting) + " DEBUG DEPENDENCY CHECK. OLD VALUE DOES NOT EXIST. NEW VALUE: " + str(value))
                        # affectedSettings.append((setting,None,value))
                        master_db_contents[setting] = value
                        for stageNode in self.stageGraph.stageList:
                            if stageNode.tag == tag:
                                affectedStages.add(stageNode.name)
                    elif(master_db_contents[setting] != value):
                        keyChangeFlag = True
                        print(str(setting) + " DEBUG DEPENDENCY CHECK. OLD VALUE: " + str(master_db_contents[setting]) + ". NEW VALUE: " + str(value))
                        # affectedSettings.append((setting,master_db_contents[setting],value))
                        master_db_contents[setting] = value
                        for stageNode in self.stageGraph.stageList:
                            if stageNode.tag == tag:
                                affectedStages.add(stageNode.name)
                elif(not setting.startswith(self.stageGraph.stageTagTuple)):
                    if(setting not in master_db_contents):
                        keyChangeFlag = True
                        print(str(setting) + " DEBUG DEPENDENCY CHECK. OLD VALUE DOES NOT EXIST. NEW VALUE: " + str(value))
                        # affectedSettings.append((setting,None,value))
                        master_db_contents[setting] = value
                        for stageNode in self.stageGraph.stageList:
                            affectedStages.add(stageNode.name)
                    elif(master_db_contents[setting] != value):
                        keyChangeFlag = True
                        print(str(setting) + " DEBUG DEPENDENCY CHECK. OLD VALUE: " + str(master_db_contents[setting]) + ". NEW VALUE: " + str(value))
                        # affectedSettings.append((setting,master_db_contents[setting],value))
                        master_db_contents[setting] = value
                        for stageNode in self.stageGraph.stageList:
                            affectedStages.add(stageNode.name)
            for setting, value in master_db_contents.items():
                if setting in _MASTER_DB_SKIP_KEYS:
                    continue
                if ".needsToRerun" in setting:    
                    if setting.startswith(stage) and value:
                        keyChangeFlag = True
                        print("DEBUG DEPENDENCY CHECK. NEEDS TO RERUN WAS TRUE")
                        # affectedSettings.append((setting,None,value))
                        master_db_contents[setting] = False
                elif(setting.startswith(tag + ".") and (setting not in new_db_contents) and not (setting.startswith(tag + ".outputs"))):
                    if master_db_contents[setting] != None:
                        keyChangeFlag = True
                        print(str(setting) + " DEBUG DEPENDENCY CHECK. OLD VALUE: " + str(master_db_contents[setting]) + ". NEW VALUE DOES NOT EXIST")
                        # affectedSettings.append((setting,None,value))
                        master_db_contents[setting] = None
                        for stageNode in self.stageGraph.stageList:
                            if stageNode.tag == tag:
                                affectedStages.add(stageNode.name)
                elif((not setting.startswith(self.stageGraph.stageTagTuple)) and (setting not in new_db_contents)):
                    if master_db_contents[setting] != None:
                        keyChangeFlag = True
                        print(str(setting) + " DEBUG DEPENDENCY CHECK. OLD VALUE: " + str(master_db_contents[setting]) + ". NEW VALUE DOES NOT EXIST")
                        # affectedSettings.append((setting,None,value))
                        master_db_contents[setting] = None
                        for stageNode in self.stageGraph.stageList:
                            affectedStages.add(stageNode.name)
            return keyChangeFlag # ,affectedSettings

        def propagateChangeFlag(propStage:str):
            affectedStages.add(propStage)
            for laterStage in self.stageGraph.stageDict[propStage].next:
                propagateChangeFlag(laterStage.name)

        # CODE FOR MANUAL EXECUTIONS. DUE TO AIRFLOW'S SEQUENTIAL EXECUTION, THIS IS NOT NECESSARY FOR SLEDGEHAMMER
        def recursiveStageCheck(stage:str) -> bool:
            stagePath.add(stage)
            prevStageFlag = False
            curStageFlag = curStageCheck(self.stageGraph.stageDict[stage].tag, stage)
            for prevStage in self.stageGraph.stageDict[stage].prev:
                #formatted like this to force check on previous stage
                if prevStage.name not in stagePath:
                    prevStageCheck = recursiveStageCheck(prevStage.name)
                    prevStageFlag = prevStageCheck or prevStageFlag
            if curStageFlag:
                propagateChangeFlag(stage)
            return prevStageFlag or curStageFlag
            

        config_change_flag = curStageCheck(self.stageGraph.stageDict[stage].tag, stage)

        if config_change_flag or force:
            propagateChangeFlag(stage)
            for affectedStage in affectedStages:
                if affectedStage != stage:
                    print("setting NeedsToReRun True for " + str(affectedStage))
                    master_db_contents[affectedStage + ".needsToRerun"] = True
                else:
                    print("setting NeedsToReRun False for " + str(affectedStage))
                    master_db_contents[affectedStage + ".needsToRerun"] = False
            if config_change_flag:
                print(f"Database changed, stages affected are {affectedStages}")
            else:
                print(f"Forced rerun of {stage}, stages affected are {affectedStages}")
            if self._hammer_dir is not None:
                master_db_contents["vlsi.hammer_dir"] = self._hammer_dir
            master_db_contents_str = json.dumps(master_db_contents, cls=HammerJSONEncoder, sort_keys=True, indent=4, separators=(',', ': '))
            self._pending_master_db = (master_path, master_db_contents_str)
        else:
            self._pending_master_db = None
            print(f"Database unchanged, can skip {stage}")
        return config_change_flag or force

    def commit_master_database(self) -> None:
        """Write the pending master database update to disk. Call only after a successful stage run."""
        if self._pending_master_db is not None:
            master_path, contents = self._pending_master_db
            master_path.write_text(contents)
            print(f"Updated Database exported to {master_path}")
            self._pending_master_db = None
            self._mirror_master_to_db(master_path, contents)

    def _mirror_master_to_db(self, master_path: Path, contents_str: str) -> None:
        """Mirror a master_database.json write into Postgres.

        The on-disk file is mutable and last-writer-wins; anything that
        clobbers it (a collision, a bad run, a fat-fingered edit) erases the
        dependency state with no way back. The mirror stores each write as a
        content-hashed pd_artifacts row (append-only history) plus the
        master_databases row for the design, so any prior state is
        recoverable. Best-effort: database trouble must never fail a flow
        that already succeeded on disk.
        """
        if os.environ.get("HAMMER_PD_CACHE", "").strip().lower() in ("", "0", "false", "no", "off"):
            return
        design = os.environ.get("HAMMER_AIRFLOW_DESIGN", "")
        if not design:
            return
        try:
            from hammer.vlsi import pd_store
            contents = json.loads(contents_str)
            pd_store.store_artifact(contents, kind="master-database", design=design)
            pd_store.store_master_database(design, contents)
            print(f"[master-db] mirrored {master_path} to postgres (design {design})")
        except Exception as e:
            brief = next((line.strip() for line in str(e).splitlines() if line.strip()), type(e).__name__)
            print(f"[master-db] WARNING: postgres mirror failed ({brief}); "
                  f"the on-disk file at {master_path} is the only copy of this write")

    def revert_rerun(self, stage: str, filename: str = "master_database.json", reason: str = "failed"):
        """
        reset NeedsToReRun True for stage after stage attempt fails

        :param filename: Output filename for master database json
        :param stage: Which stage's database is being checked
        :param reason: "failed" after a failed attempt, "pending" for the mark set before the tool runs
        :return: none
        """
        master_path = Path(filename)
        master_db_contents: Optional[dict]
        try:
            text = master_path.read_text()
            if text.strip() == "":
                raise ValueError("master database file is empty")
            loaded = json.loads(text)
            master_db_contents = loaded if isinstance(loaded, dict) else None
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            master_db_contents = dict()

        if reason == "pending":
            print(f"marking {stage} needs-rerun until this run completes")
        else:
            print("setting NeedsToReRun True for " + str(stage))
            print(f"STAGE FAILED, REQUIRING RERUN")
        master_db_contents[stage + ".needsToRerun"] = True
        master_db_contents_str = json.dumps(master_db_contents, cls=HammerJSONEncoder, sort_keys=True, indent=4, separators=(',', ': '))
        master_path.write_text(master_db_contents_str)
        print(f"Updated Database exported to {master_path}")
        self._mirror_master_to_db(master_path, master_db_contents_str)

def load_config_from_string(contents: str, is_yaml: bool, path: str = "unspecified") -> dict:
    """
    Load config from a string by loading it and unpacking it.

    :param contents: Contents of the config.
    :param is_yaml: True if the contents are yaml.
    :param path: Path to the folder/package where the config file is located.
    :return: Loaded config dictionary, unpacked.
    """
    # Expand any environment variables.
    contents = os.path.expandvars(contents)

    unpacked = unpack(load_yaml(contents) if is_yaml else json.loads(contents))
    unpacked[_CONFIG_PATH_KEY] = path
    return unpacked


def load_config_from_defaults(package: str, types: bool = False) -> Tuple[List[dict], List[dict]]:
    """
    Load config from a package's defaults.

    :param package: Package name
    :param types: True if the types file(s) is to also be read
    :return: Loaded config dictionary
    """
    package_path = importlib.resources.files(package)
    json_file = package_path / "defaults.json"
    json_types_file = package_path / "defaults_types.json"
    yaml_file = package_path / "defaults.yml"
    yaml_types_file = package_path / "defaults_types.yml"
    config_list: List[dict] = []
    config_types_list: List[dict] = []
    if json_file.is_file():
        config_list.append(load_config_from_string(json_file.read_text(), False, str(package_path)))
    if json_types_file.is_file() and types:
        config_types_list.append(load_config_from_string(json_types_file.read_text(), False, str(package_path)))
    if yaml_file.is_file():
        config_list.append(load_config_from_string(yaml_file.read_text(), True, str(package_path)))
    if yaml_types_file.is_file() and types:
        config_types_list.append(load_config_from_string(yaml_types_file.read_text(), True, str(package_path)))
    return (config_list, config_types_list)

def combine_configs(configs: Iterable[dict]) -> dict:
    """
    Combine the given list of *unpacked* configs into a single config.
    Later configs in the list will override the earlier configs.

    :param configs: List of configs.
    :param handle_meta: Handle meta configs?
    :return: A loaded config dictionary.
    """
    expanded_config_reduce = reduce(update_and_expand_meta, configs, {})  # type: dict
    expanded_config = deepdict(expanded_config_reduce)  # type: dict
    expanded_config_orig = deepdict(expanded_config)  # type: dict

    # Now, we need to handle lazy* metas.
    lazy_metas = {}

    meta_dict_keys = list(expanded_config.keys())
    meta_keys = list(filter(lambda k: k.endswith("_meta"), meta_dict_keys))

    # Graph to keep track of which lazy settings depend on others.
    # key1 -> key2 means key2 depends on key1
    graph = {}  # type: Dict[str, Tuple[List[str], List[str]]]

    meta_len = len("_meta")
    for meta_key in meta_keys:
        setting = meta_key[:-meta_len]  # type: str
        lazy_meta_type = expanded_config[meta_key]  # type: str

        assert lazy_meta_type.startswith("lazy"), "Should have only lazy metas left now"

        # Create lazy_metas without the lazy part.
        # e.g. what used to be a lazysubst just becomes a plain subst since everything is fully resolved now.
        meta_type = lazy_meta_type[len("lazy"):]
        lazy_metas[meta_key] = meta_type
        lazy_metas[setting] = expanded_config[setting]  # copy over the template too

        # Build the graph of which lazy settings depend on what.

        # Always ensure that this lazy setting's node exists even if it has no dependencies.
        if setting not in graph:
            graph[setting] = ([], [])

        for target_var in get_meta_directives()[meta_type].target_settings(setting, expanded_config[setting]):
            # Make sure the order in which we delete doesn't affect this
            # search, since expanded_config might have some deleted stuff.
            if target_var + "_meta" in expanded_config_orig:
                # Add a dependency for target -> this setting
                if target_var not in graph:
                    graph[target_var] = ([], [])
                graph[target_var][0].append(setting)
                graph[setting][1].append(target_var)
            else:
                # The target setting that this depends on is not a lazy setting.
                pass

        # Delete from expanded_config
        del expanded_config[meta_key]
        del expanded_config[setting]

    if len(graph) > 0:
        # Find all the starting nodes (no incoming edges).
        starting_nodes = list(
            map(lambda key_val: key_val[0], filter(lambda key_val: len(key_val[1][1]) == 0, graph.items())))

        # Sort starting nodes for determinism.
        starting_nodes = sorted(starting_nodes)

        if len(starting_nodes) == 0:
            raise ValueError("There appears to be a loop of lazy settings")

        # List of settings to expand first according to topological sort.
        settings_ordered = topological_sort(graph, starting_nodes)  # type: List[str]

        def combine_meta(config_dict: dict, meta_setting: str) -> dict:
            # Merge in the metas in the given order.
            return update_and_expand_meta(config_dict, {
                meta_setting: lazy_metas[meta_setting],
                meta_setting + "_meta": lazy_metas[meta_setting + "_meta"]
            })

        final_dict = reduce(combine_meta, settings_ordered, expanded_config)  # type: dict
    else:
        final_dict = deepdict(expanded_config)

    # Remove any temporary keys.
    for key in HammerDatabase.internal_keys():
        if key in final_dict:
            del final_dict[key]

    return final_dict

class NamedType(Enum):
    STR = "str"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    LIST = "list"
    DICT = "dict"
    ANY = "Any"

class ConfigType(NamedTuple):
    """
    Class for a parsed configuration type.

    :param primary: the outermost type on a configuration.
    :param optional: if the type is an Optional type.
    :param secondary: the type within the type, i.e. what is in a list.
    :param tertiary_k: the key type stored in a dictionary.
    :param tertiary_v: the value type stored in a dictionary.
    """
    primary: NamedType
    optional: bool = False
    secondary: NamedType = NamedType.ANY
    tertiary_k: NamedType = NamedType.ANY
    tertiary_v: NamedType = NamedType.ANY

PRIMARY_REGEX = re.compile(r"(\w+)")
INNER_REGEX = re.compile(r"\w+\[(.+)\]")
DICT_REGEX = re.compile(r"\w+\[(\w+), (\w+)\]")

def parse_setting_type(setting_type: str) -> ConfigType:
    """
    Parses a configuration type.
    :param setting_type: The string form of a setting configuration.
    :return: A configuration type dataclass with info about the type.
    """
    m_prim = re.search(PRIMARY_REGEX, setting_type)
    m_sec = re.search(INNER_REGEX, setting_type)

    if m_prim is None:
        raise RuntimeError("Not a valid configuration type")
    primary_type = m_prim.group(0)

    if primary_type == "Optional":
        if m_sec is None:
            raise RuntimeError("Not a valid inner configuration type")
        opt_type = m_sec.group(1)

        recursive_type = parse_setting_type(opt_type)
        return ConfigType(
            NamedType(recursive_type.primary),
            optional=True,
            secondary=NamedType(recursive_type.secondary),
            tertiary_k=NamedType(recursive_type.tertiary_k),
            tertiary_v=NamedType(recursive_type.tertiary_v)
        )
    if primary_type == "list":
        if m_sec is None:
            raise RuntimeError("Not a valid inner configuration type")
        secondary_type_full = m_sec.group(1)

        m_sec_flat = re.search(PRIMARY_REGEX, secondary_type_full)
        if m_sec_flat is None:
            raise RuntimeError("Not a valid inner configuration type")
        secondary_type_flat = m_sec_flat.group(0)

        if secondary_type_flat == "dict":
            m_sec_inner = re.search(DICT_REGEX, secondary_type_full)
            if m_sec_inner is None:
                raise RuntimeError("Not a valid inner dictionary type")
            tertiary_k, tertiary_v = m_sec_inner.groups()[:2]

            return ConfigType(
                NamedType(primary_type),
                secondary=NamedType(secondary_type_flat),
                tertiary_k=NamedType(tertiary_k),
                tertiary_v=NamedType(tertiary_v)
            )
        else:
            return ConfigType(NamedType(primary_type), secondary=NamedType(secondary_type_flat))
    return ConfigType(NamedType(primary_type))
