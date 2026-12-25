# TracWiki syntax for tickets and wiki pages

Before writing a wiki page, call `wiki_conventions()`. It returns the style this instance declares, and its page templates. Follow them where they differ from this page.

## Basics

| To get | Write |
|--------|-------|
| heading | `== Title ==` |
| heading with a chosen anchor | `== Title == #my-anchor` |
| bold, italic | `'''bold'''`, `''italic''` |
| inline code | `` `code` `` |
| bullet, numbered item | ` * item`, ` 1. item` (one leading space) |
| nested item | two more leading spaces |
| line break | `[[BR]]` |
| table header, row | `\|\|= Name =\|\|= Value =\|\|`, `\|\| a \|\| b \|\|` |
| link with a label | `[https://example.org label]` |
| wiki page link | `[[Some/Page]]`, `[[Some/Page\|label]]` |

A code block starts with `{{{` and ends with `}}}`, each on a new line. A language goes right after the opening braces:

```
{{{#!python
print("x")
}}}
```

Markdown does not work, apart from `**bold**`: `# Title`, fenced blocks and `[label](url)` show up as plain text or broken markup.

## Ticket links

- `#12` always links to ticket 12 **on the instance where the text is stored**. Do not use `#` for list items, findings or GitHub issues: write "finding 3", "PR 29".
- A ticket on another instance is `prefix:#12`, with the prefix every time it is mentioned.
- A wiki page on another instance is `prefix:wiki:Some/Page`. Without `wiki:` it looks like a link and leads to an error page.
- `list_instances()` shows the instances. The page `InterTrac` on the instance lists the prefixes that work there.
- `comment:3` means comment 3 of the ticket it is written on. For another ticket write `ticket:12#comment:3`.

## Where a short link ends

A short link such as `prefix:#12` or `ticket:12` runs up to the next space. Punctuation at its end is left out; letters are not.

| Written | Result |
|---------|--------|
| `prefix:#12.` | correct |
| `(prefix:#12),` | correct |
| `prefix:#12's` | broken |
| `prefix:#12/#13` | broken |

Rephrase, or use a label: `[prefix:#12 ticket 12]'s`.

## Text that becomes a link by accident

- A CamelCase word links to the wiki page of that name if there is one. A `!` before it prevents that: `!CamelCase`.
- `!` works in front of anything Trac would otherwise format: `!#12`, `!CamelCase`, `![[Macro]]`. Before other words it stays visible: `!NASA` and `!hello` show the `!`.
- `!` is never needed in inline code, in code blocks or in link labels. It stays visible there. In a link target it breaks the link.
- Put commit hashes and revision numbers such as `r12` in backticks. A bare one can become a link to a changeset.

## Anchors

Trac makes a heading's anchor by dropping spaces and punctuation. It keeps the case: `== Open points ==` has the anchor `Openpoints`, not `open-points`. To link to a heading from elsewhere, give it an anchor of its own with `== Open points == #open-points`, then link to `[[Some/Page#open-points]]`.
