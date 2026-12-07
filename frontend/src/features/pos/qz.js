// QZ Tray connection + per-machine direct-printing settings.
//
// QZ Tray is a small helper app installed on each POS machine. The POS talks
// to it over a local websocket; every request is signed by the server
// (losand.api.printing.sign_qz_message) so QZ prints silently, without asking.
// Settings live in this browser's localStorage because printers belong to the
// machine, not to the user or the POS Profile.

import qz from "qz-tray"
import { reactive } from "vue"
import { call } from "@/lib/api"

const STORAGE_KEY = "losand.pos.qz"

const DEFAULTS = {
  enabled: false,
  receiptPrinter: "",
  kitchenPrinter: "",
  dots: 576, // print-head width: 576 = 80mm roll, 384 = 58mm roll
  cut: true,
}

function load() {
  try {
    return { ...DEFAULTS, ...JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}") }
  } catch {
    return { ...DEFAULTS }
  }
}

export const qzSettings = reactive(load())
export const qzState = reactive({ connected: false, connecting: false, error: "", printers: [] })

export function saveQzSettings() {
  localStorage.setItem(STORAGE_KEY, JSON.stringify({ ...qzSettings }))
}

let configured = false
function configure() {
  if (configured) return
  configured = true
  qz.api.setPromiseType((resolver) => new Promise(resolver))
  qz.security.setCertificatePromise((resolve, reject) =>
    call("losand.api.printing.get_qz_certificate").then(resolve, reject),
  )
  qz.security.setSignatureAlgorithm("SHA512")
  qz.security.setSignaturePromise((toSign) => (resolve, reject) =>
    call("losand.api.printing.sign_qz_message", { message: toSign }).then(resolve, reject),
  )
  qz.websocket.setClosedCallbacks(() => {
    qzState.connected = false
  })
}

export async function connectQz() {
  configure()
  if (qz.websocket.isActive()) {
    qzState.connected = true
    return true
  }
  qzState.connecting = true
  qzState.error = ""
  try {
    await qz.websocket.connect({ retries: 1, delay: 1 })
    qzState.connected = true
    return true
  } catch (e) {
    qzState.connected = false
    qzState.error = e?.message || String(e)
    return false
  } finally {
    qzState.connecting = false
  }
}

export async function findPrinters() {
  if (!(await connectQz())) return []
  const list = await qz.printers.find()
  qzState.printers = Array.isArray(list) ? list : [list]
  return qzState.printers
}

// True when this machine is set up to print `role` ("receipt" | "kitchen") directly.
export function directPrinterFor(role) {
  if (!qzSettings.enabled) return ""
  return role === "kitchen" ? qzSettings.kitchenPrinter || qzSettings.receiptPrinter : qzSettings.receiptPrinter
}

// Plain-ASCII test slip (no server round-trip) to check printer + cutter.
export async function printTestPage(printer) {
  if (!(await connectQz())) throw new Error(qzState.error || "QZ Tray is not running")
  const data = [
    "\x1B\x40",
    "\x1B\x61\x01", // centre
    "\x1B\x45\x01Los Andalus POS\x1B\x45\x00\n",
    "QZ Tray direct printing OK\n",
    `${printer}\n`,
    `${new Date().toLocaleString("en-GB")}\n`,
    "\x1B\x64\x03",
  ]
  if (qzSettings.cut) data.push("\x1D\x56\x01")
  await qz.print(qz.configs.create(printer), data)
}

// The site's public certificate, saved as `override.crt` for QZ Tray's folder.
export async function downloadCertificate() {
  const pem = await call("losand.api.printing.get_qz_certificate")
  const url = URL.createObjectURL(new Blob([pem], { type: "application/x-x509-ca-cert" }))
  const a = Object.assign(document.createElement("a"), { href: url, download: "override.crt" })
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

// Print a server-rendered receipt image as ESC/POS raster, then cut.
export async function printImageDirect(printer, base64Png) {
  if (!(await connectQz())) throw new Error(qzState.error || "QZ Tray is not running")
  const config = qz.configs.create(printer)
  const data = [
    "\x1B\x40", // ESC @ — reset the printer
    {
      type: "raw",
      format: "image",
      flavor: "base64",
      data: base64Png,
      options: { language: "ESCPOS", dotDensity: "double" },
    },
    "\x1B\x64\x03", // ESC d 3 — feed 3 lines past the cutter
  ]
  if (qzSettings.cut) data.push("\x1D\x56\x01") // GS V 1 — partial cut
  await qz.print(config, data)
}
