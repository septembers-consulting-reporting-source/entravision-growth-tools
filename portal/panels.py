"""Round 152a (docket item 2): the one Close for every panel.

Jefe: "Every sheet, drawer, picker and dialog has a visible Close and a
Cancel, closes on Escape and on a tap outside, and returns focus to what
opened it." A panel the server draws is marked data-panel and carries CLOSE
(a form carries CANCEL too); static/panels.js closes every one of them the
same way. static/date-control.js draws the same CLOSE for the pages drawn in
the browser.
"""

CLOSE = ("<button type='button' class='panel-close' data-panel-close aria-label='Close'>"
         "<span aria-hidden='true'>&times;</span><span class='panel-close-l'>Close</span></button>")
CANCEL = "<button type='button' class='btn ghost panel-cancel' data-panel-close>Cancel</button>"


def head(title_html: str) -> str:
    """A panel's top row: its title (already escaped) and Close."""
    return f"<div class='panel-head'>{title_html}{CLOSE}</div>"
