/** The page's one-line warning about its latest data; nothing when there is none. */
export function Notice({ children }: { children?: string | null }) {
  return children ? (
    <p className="ui-notice" role="status">
      {children}
    </p>
  ) : null;
}
