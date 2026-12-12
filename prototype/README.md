# First runnable prototype

Requires Python 3.10+ only. From repository root:

    python -m prototype.demo
    python -m unittest prototype.test_core -v

Windows: use py -3 instead of python if necessary. Ubuntu: use python3.

This is a mock desktop, not remote control, streaming perception or MCP. It demonstrates state revisions, element IDs, bounded event history, command authorization, stale-target rejection, duplicate rejection, local simulated verification and stop. No dependency installation, model downloads, OS input or network access.

T0 upstream audit remains open. This isolated original-code experiment does not import upstream code or select a license. Next: actual native capture and vision adapters after platform/license audit, with mock contract retained for CI.
