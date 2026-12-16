import { createRoot } from "react-dom/client";
import "./styles/fonts.css";
import "./index.css";
import { App } from "./app";

createRoot(document.getElementById("root")!).render(<App />);
