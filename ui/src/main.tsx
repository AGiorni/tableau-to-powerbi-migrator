import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { NewRunScreen } from "./NewRunScreen";
import { PageScreen } from "./PageScreen";
import { RunScreen } from "./RunScreen";
import { RunsScreen } from "./RunsScreen";
import "./styles.css";

// Routes live in the hash (#/run/<key>, #/run/<key>/page/<name>, #/new), so the server needs no
// fallback for them and a link to a run can be bookmarked.
function useRoute(): string[] {
  const read = () => window.location.hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const changed = () => setRoute(read());
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, []);
  return route;
}

function App() {
  const route = useRoute();
  let screen;
  if (route[0] === "run" && route[1] && route[2] === "page" && route[3]) {
    screen = <PageScreen runKey={route[1]} page={route[3]} />;
  } else if (route[0] === "run" && route[1]) {
    screen = <RunScreen runKey={route[1]} tab={route[2]} />;
  } else if (route[0] === "new") {
    screen = <NewRunScreen />;
  } else {
    screen = <RunsScreen />;
  }
  return (
    <>
      <header className="top">
        <a href="#/" className="brand">
          t2pbi <span>migration supervisor</span>
        </a>
        <nav>
          <a href="#/">Runs</a>
          <a href="#/new" className="button primary small">
            New migration
          </a>
        </nav>
      </header>
      <main>{screen}</main>
    </>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
