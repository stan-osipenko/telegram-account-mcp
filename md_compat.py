"""Common Markdown habits that Telethon's markdown parser would leave as literal characters."""
import re

_MD_PROTECTED = re.compile(r'```.*?```|`[^`\n]*`|\]\([^)\s]*\)|https?://\S+', re.S)
_MD_SINGLE = [(re.compile(r'(?<![\w*])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?![\w*])'), r'**\1**'),
              (re.compile(r'(?<![\w_])_(?=[^\s_])([^_\n]*?[^\s_])_(?![\w_])'), r'__\1__')]


def normalize_markdown(text):
    """Telethon markdown knows **bold** and __italic__ only; *bold* and _italic_ (common Markdown)
    would reach the chat as literal asterisks and underscores. Double them, leaving code, link
    targets, URLs, words like snake_case and existing ** / __ alone."""
    def fix(part):
        for pattern, replacement in _MD_SINGLE:
            part = pattern.sub(replacement, part)
        return part
    out, last = [], 0
    for match in _MD_PROTECTED.finditer(text):
        out += [fix(text[last:match.start()]), match.group(0)]
        last = match.end()
    return ''.join(out + [fix(text[last:])])
