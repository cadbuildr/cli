"""Shell completion scripts and the command reference, generated from the parser.

``cadbuildr completion -s bash|zsh|fish`` prints a script to source (like
``gh completion``); ``cadbuildr reference`` (also ``cadbuildr help
reference``) prints every command with its usage, like ``gh help reference``.
Both walk the same argparse tree the CLI runs, generated commands included
(from the cached Hub command registry), so they never list a command that
doesn't exist.
"""

from __future__ import annotations

import argparse
from typing import Iterator


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:  # noqa: SLF001 — argparse has no public walk API
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            visible = {a.dest for a in action._choices_actions}  # noqa: SLF001
            return {n: p for n, p in action.choices.items() if n in visible}
    return {}


def _flags(parser: argparse.ArgumentParser) -> list[str]:
    out: list[str] = []
    for action in parser._actions:  # noqa: SLF001
        if action.help == argparse.SUPPRESS:
            continue
        out.extend(s for s in action.option_strings if s.startswith("--"))
    return out


def walk(
    parser: argparse.ArgumentParser,
) -> Iterator[tuple[str, str, argparse.ArgumentParser]]:
    """(group, verb, parser) for every visible leaf; verb is "" for a leaf group."""
    for group, gparser in _subparsers(parser).items():
        verbs = _subparsers(gparser)
        if not verbs:
            yield group, "", gparser
        for verb, vparser in verbs.items():
            yield group, verb, vparser


def bash(parser: argparse.ArgumentParser) -> str:
    groups = _subparsers(parser)
    cases_verbs = []
    cases_flags = []
    for group, gparser in groups.items():
        verbs = _subparsers(gparser)
        if verbs:
            cases_verbs.append(f'      {group}) words="{" ".join(verbs)}" ;;')
        for verb, vparser in verbs.items():
            cases_flags.append(
                f'      "{group} {verb}") words="{" ".join(_flags(vparser))}" ;;'
            )
        if not verbs:
            cases_flags.append(
                f'      "{group} "*) words="{" ".join(_flags(gparser))}" ;;'
            )
    return f"""# cadbuildr bash completion: eval "$(cadbuildr completion -s bash)"
_cadbuildr() {{
  local cur="${{COMP_WORDS[COMP_CWORD]}}" words=""
  if [ "$COMP_CWORD" -eq 1 ]; then
    words="{" ".join(groups)} --help --version"
  elif [ "$COMP_CWORD" -eq 2 ]; then
    case "${{COMP_WORDS[1]}}" in
{chr(10).join(cases_verbs)}
    esac
  else
    case "${{COMP_WORDS[1]}} ${{COMP_WORDS[2]}}" in
{chr(10).join(cases_flags)}
    esac
  fi
  COMPREPLY=($(compgen -W "$words" -- "$cur"))
}}
complete -o default -F _cadbuildr cadbuildr
"""


def zsh(parser: argparse.ArgumentParser) -> str:
    return (
        '# cadbuildr zsh completion: eval "$(cadbuildr completion -s zsh)"\n'
        "autoload -U +X bashcompinit && bashcompinit\n" + bash(parser)
    )


def fish(parser: argparse.ArgumentParser) -> str:
    groups = _subparsers(parser)
    lines = [
        "# cadbuildr fish completion: cadbuildr completion -s fish | source",
        "complete -c cadbuildr -f",
    ]
    for group, gparser in groups.items():
        desc = (gparser.description or "").split("\n")[0].replace("'", "")
        lines.append(
            f"complete -c cadbuildr -n __fish_use_subcommand -a {group} -d '{desc[:60]}'"
        )
        for verb in _subparsers(gparser):
            lines.append(
                f"complete -c cadbuildr -n '__fish_seen_subcommand_from {group}' -a {verb}"
            )
    return "\n".join(lines) + "\n"


SHELLS = {"bash": bash, "zsh": zsh, "fish": fish}


def reference(parser: argparse.ArgumentParser) -> str:
    """Markdown reference of every command (``cadbuildr reference``)."""
    out = [f"# {parser.prog} reference", ""]
    for group, verb, sub in walk(parser):
        name = f"{parser.prog} {group} {verb}".rstrip()
        out.append(f"## `{name}`")
        out.append("")
        if sub.description:
            out.append(sub.description.strip())
            out.append("")
        out.append("```")
        out.append(sub.format_help().strip())
        out.append("```")
        out.append("")
    return "\n".join(out)
