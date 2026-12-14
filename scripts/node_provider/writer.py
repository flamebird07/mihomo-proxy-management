"""Atomic provider YAML writer.

The output file is the only local artifact this module produces.  No state or
cache file is ever written.  The target directory must already exist; the
temporary file is created in that same directory and ``os.replace`` makes the
swap atomic on Windows/POSIX.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import yaml

TEMP_PREFIX = ".node_provider."
TEMP_SUFFIX = ".tmp"

#: Scalars YAML reads back as numbers/booleans rather than strings.  A bare
#: ``57506e11`` becomes the float 5.7506e15, so a REALITY ``short-id`` reaches
#: the kernel as a number and it rejects the whole file provider ("proxy N
#: error: invalid REALITY short ID") - every group using it then has no
#: members at all.  Such values must be emitted quoted.
_AMBIGUOUS_SCALAR = re.compile(
    r"""^(?:
        [-+]?(?:\d[\d_]*)(?:\.\d*)?(?:[eE][-+]?\d+)   # int/float with exponent
      | [-+]?(?:\.\d+|\d*\.\d+)(?:[eE][-+]?\d+)?      # decimal point
      | [-+]?\d[\d_]*                                  # plain integer
      | true|false|yes|no|on|off|null|~                # bool/null words
    )$""",
    re.IGNORECASE | re.VERBOSE,
)


class _QuotedStringDumper(yaml.SafeDumper):
    """Dump ambiguous scalars quoted, so strings stay strings."""


def _represent_string(dumper: yaml.SafeDumper, value: str):
    style = '"' if _AMBIGUOUS_SCALAR.match(value) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_QuotedStringDumper.add_representer(str, _represent_string)


class OutputError(Exception):
    """Output path is unusable (missing directory, unwritable target)."""


def render_provider(proxies: List[Dict[str, Any]]) -> str:
    document = {"proxies": list(proxies)}
    return yaml.dump(document, Dumper=_QuotedStringDumper, allow_unicode=True,
                     sort_keys=False, default_flow_style=False, width=120)


def atomic_write(path: str, proxies: List[Dict[str, Any]]) -> str:
    target = Path(path)
    directory = target.parent if str(target.parent) else Path(".")
    if not directory.is_dir():
        raise OutputError("output directory does not exist")
    text = render_provider(proxies)
    fd, temporary = tempfile.mkstemp(dir=str(directory), prefix=TEMP_PREFIX,
                                     suffix=TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, str(target))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return str(target)
