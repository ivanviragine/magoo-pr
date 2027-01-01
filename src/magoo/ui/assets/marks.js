// Crossby draws the icons. The other scripts on this page are not modules, so they get them here.
import {participantIcon, toolIcon} from "./icons.js";

// Only for the built-in lenses. A project lens can have any name.
const lensIcon = id => participantIcon(id === "tests" ? "tester" : id);
Object.assign(window, {lensIcon, toolIcon});
