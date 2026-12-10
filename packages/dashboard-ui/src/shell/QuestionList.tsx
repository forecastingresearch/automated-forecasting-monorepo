// The questions a view shows one at a time: a list beside the content, and
// the same choice as a menu for a card drawn without the list.
import { Fragment, type ReactNode, useRef } from "react";
import { Down } from "./icons.tsx";
import { Menu } from "./Menu.tsx";

export interface QuestionItem {
  id: string;
  label: ReactNode;
  /** A heading above the first item of each group. */
  group?: string | null;
  /** Any CSS colour, for the square before the label. Without one the square is the ink colour. */
  color?: string | null;
}

interface Props {
  items: QuestionItem[];
  /** The id of the question shown. */
  value: string;
  onChange: (id: string) => void;
}

const Swatch = ({ color }: { color?: string | null }) => <span className="swatch" style={color ? { background: color } : undefined} aria-hidden="true" />;

/**
 * The list, as the first child of `.with-list`. It stays under the top bar
 * while the content scrolls; on a phone it is one row of pills that scrolls sideways.
 */
export function QuestionList({ items, value, onChange }: Props) {
  const nav = useRef<HTMLElement>(null);
  function choose(id: string) {
    onChange(id);
    // The reader may be far down the content: bring its top back into view.
    const layout = nav.current?.closest(".with-list");
    if (layout && layout.getBoundingClientRect().top < 0) layout.scrollIntoView?.({ block: "start" });
  }
  return (
    <nav className="question-list" aria-label="Questions" ref={nav}>
      {items.map((item, index) => (
        <Fragment key={item.id}>
          {item.group && item.group !== items[index - 1]?.group && <div className="group">{item.group}</div>}
          <button type="button" aria-pressed={item.id === value} onClick={() => choose(item.id)}>
            <Swatch color={item.color} />
            <span>{item.label}</span>
          </button>
        </Fragment>
      ))}
    </nav>
  );
}

/**
 * The same choice as a menu, for a card's controls. The menu opens from the
 * button's left edge: the controls wrap to the card's left side in a narrow
 * card, and a menu hung from the right edge would leave the screen there.
 */
export function QuestionMenu({ items, value, onChange }: Props) {
  return (
    <Menu
      label="Questions"
      className="tool"
      button={
        <>
          <span>Question: {items.find((item) => item.id === value)?.label}</span> <Down />
        </>
      }
    >
      {items.map((item) => (
        <button key={item.id} type="button" aria-pressed={item.id === value} onClick={() => onChange(item.id)}>
          <Swatch color={item.color} />
          {item.label}
        </button>
      ))}
    </Menu>
  );
}
