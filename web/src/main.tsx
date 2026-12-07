import { createRoot } from "react-dom/client";
import "@fontsource-variable/manrope";
import "./index.css";
import { App } from "./app";

createRoot(document.getElementById("root")!).render(<App />);
