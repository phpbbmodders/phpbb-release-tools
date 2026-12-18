#!/usr/bin/env python3
"""Run an existing Orca launcher for logged announcements in a private session.

page_orca.py starts this with the Python that runs Orca (the launcher's own
interpreter), never the phpbb-test-board virtualenv. It is kept in step with
accessibility-toolkit-setup/scripts/orca_announcement_runner.py in
phpbbmodders/phpbb-skills; fix both together.

Works with the older Orca launcher (``--user-prefs``, ``otherOrcas``,
``orca.speech.init``; Orca 42 was used) and the newer one (preferences under
``$XDG_DATA_HOME/orca``, settings in GSettings, ``other_orcas``,
``SpeechManager.start_speech``; Orca 50 was used). In both, Orca's real event
handling and speech generation run, and each announcement is written to the
debug log as ``SPEECH OUTPUT:``; only the audio backend is left off.
"""
import argparse
import builtins
import os
from pathlib import Path
import runpy
import sys


def disable_audio() -> None:
    """Keep Orca from starting a speech server, so it only logs announcements."""
    import orca.speech  # pylint: disable=import-outside-toplevel
    if hasattr(orca.speech, 'init'):
        orca.speech.init = lambda: None
        return
    from orca import speech_manager  # pylint: disable=import-outside-toplevel
    # With no server, orca.speech logs each utterance instead of speaking it.
    speech_manager.SpeechManager.start_speech = lambda *_args, **_kwargs: None


def main() -> int:
    """Validate isolation and paths, then delegate event handling to real Orca."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--entrypoint', type=Path, required=True,
                        help='the Orca launcher script, e.g. /usr/bin/orca')
    parser.add_argument('--module-dir', type=Path, required=True,
                        help='the directory holding the orca Python package')
    parser.add_argument('--prefs-dir', type=Path, required=True,
                        help='private preferences directory; with the newer '
                             'launcher it becomes XDG_DATA_HOME, so Orca uses '
                             'its orca/ subfolder')
    parser.add_argument('--debug-log', type=Path, required=True,
                        help='file for Orca\'s debug log, which holds the '
                             'SPEECH OUTPUT lines')
    args = parser.parse_args()
    if (os.environ.get('A11Y_ISOLATED_SESSION') != '1'
            or not os.environ.get('DISPLAY')
            or not os.environ.get('DBUS_SESSION_BUS_ADDRESS')):
        parser.error('Use a private Xvfb/D-Bus session and A11Y_ISOLATED_SESSION=1')
    if not args.entrypoint.is_file() or not (args.module_dir / 'orca').is_dir():
        parser.error('Provide the verified Orca entrypoint and Python module directory')
    args.prefs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.debug_log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    launcher_text = args.entrypoint.read_text(encoding='utf-8')
    old_launcher = '--user-prefs' in launcher_text
    if not old_launcher:
        # The newer Orca reads its preferences from XDG_DATA_HOME and its
        # settings from GSettings: keep both away from the user's own.
        os.environ['XDG_DATA_HOME'] = str(args.prefs_dir.resolve())
        os.environ['GSETTINGS_BACKEND'] = 'memory'
    sys.path.insert(0, str(args.module_dir.resolve()))
    disable_audio()
    sys.argv = [str(args.entrypoint), '--debug-file', str(args.debug_log)]
    if old_launcher:
        sys.argv += ['--disable', 'braille', '--user-prefs', str(args.prefs_dir)]
    launcher = runpy.run_path(str(args.entrypoint), run_name='isolated_orca')
    entry = launcher['main']
    # Orca opens its debug log with normal buffering, so announcements would only
    # reach the file in 8 KB blocks or at exit: open that one file line-buffered
    debug_log = str(args.debug_log)

    def open_line_buffered(file, mode='r', *rest, **options):
        if str(file) == debug_log and 'w' in mode and not rest and 'buffering' not in options:
            options['buffering'] = 1
        return builtins.open(file, mode, *rest, **options)

    entry.__globals__['open'] = open_line_buffered
    # A host reader can coexist with this private session. Never replace it.
    for guard in ('otherOrcas', 'other_orcas'):
        if guard in entry.__globals__:
            entry.__globals__[guard] = lambda: []
    return entry()


if __name__ == '__main__':
    raise SystemExit(main())
