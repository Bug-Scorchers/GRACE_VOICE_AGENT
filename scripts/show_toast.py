"""Show a Windows test notification (toast), for the M8 acceptance check.

    uv run python scripts/show_toast.py
    uv run python scripts/show_toast.py --title "Rahul" --body "are you coming?"

With GRACE running, the toast should be announced within about a second:
"Windows PowerShell: GRACE test. This is a test notification." (earcon + subtitle + speech).

The toast is posted under Windows PowerShell's app id, which every Windows install has, so no
registration is needed. Windows only (winsdk).
"""

from __future__ import annotations

import argparse
import sys
from xml.sax.saxutils import escape

POWERSHELL_AUMID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"


def toast_xml(title: str, body: str) -> str:
    return (
        "<toast><visual><binding template='ToastGeneric'>"
        f"<text>{escape(title)}</text><text>{escape(body)}</text>"
        "</binding></visual></toast>"
    )


def show(title: str, body: str, app_id: str = POWERSHELL_AUMID) -> None:
    from winsdk.windows.data.xml.dom import XmlDocument
    from winsdk.windows.ui.notifications import ToastNotification, ToastNotificationManager

    doc = XmlDocument()
    doc.load_xml(toast_xml(title, body))
    notifier = ToastNotificationManager.create_toast_notifier(app_id)
    notifier.show(ToastNotification(doc))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--title", default="GRACE test")
    parser.add_argument("--body", default="This is a test notification.")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        print("Windows only.")
        return 1
    show(args.title, args.body)
    print(f"Toast shown: {args.title!r} / {args.body!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
