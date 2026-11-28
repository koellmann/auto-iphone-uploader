// Gives the app's own page one thing: dragging a clip copied from the iPhone into another program.
// The window checks the file before it starts the drag (see main.js).
"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("iphoneBridge", {
  startDrag: (file) => ipcRenderer.send("iphone-drag", String(file)),
});
