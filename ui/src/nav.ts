// Moving between screens: routes live in the hash (main.tsx).
export function go(...parts: string[]) {
  window.location.hash = "/" + parts.map(encodeURIComponent).join("/");
}
