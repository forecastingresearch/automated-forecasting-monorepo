// The survey is written in a little Markdown: inline links and emphasis, with
// paragraphs and "- " lists as blocks. These render it without innerHTML.
import { Fragment, type ReactNode } from "react";

const TOKENS = /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*/g;

/** Inline text with [label](url), **strong** and *emphasis*. */
export function SurveyText({ text }: { text: string }) {
  const parts: ReactNode[] = [];
  let end = 0;
  for (const match of text.matchAll(TOKENS)) {
    parts.push(text.slice(end, match.index));
    const [, label, url, strong, emphasis] = match;
    if (url) parts.push(<a href={url}>{label}</a>);
    else if (strong) parts.push(<strong>{strong}</strong>);
    else parts.push(<em>{emphasis}</em>);
    end = match.index + match[0].length;
  }
  parts.push(text.slice(end));
  return (
    <>
      {parts.map((part, index) => (
        <Fragment key={index}>{part}</Fragment>
      ))}
    </>
  );
}

/** Blocks separated by blank lines: a list where a block starts with "- ", else a paragraph. */
export function SurveyBlocks({ text }: { text: string }) {
  return (
    <>
      {text
        .trim()
        .split(/\n\s*\n/)
        .map((block, index) =>
          block.startsWith("- ") ? (
            <ul key={index}>
              {block
                .slice(2)
                .split(/\n- /)
                .map((item, n) => (
                  <li key={n}>
                    <SurveyText text={item} />
                  </li>
                ))}
            </ul>
          ) : (
            <p key={index}>
              <SurveyText text={block} />
            </p>
          ),
        )}
    </>
  );
}
