// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./cockpit.css";

const el = document.getElementById("root");
if (el) {
    createRoot(el).render(<App />);
}
