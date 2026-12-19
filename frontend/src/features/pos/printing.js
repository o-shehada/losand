// Receipt printing for the POS — one document at a time, through a queue.
//
// 1. Direct (QZ Tray), when enabled on this machine (see ./qz.js): the server
//    renders the Print Format to an image exactly as long as the receipt
//    (losand.api.printing.get_print_image) and QZ sends it to the thermal
//    printer as ESC/POS + cut. No dialog, no wasted paper.
// 2. Browser fallback (QZ off, not running, or failing): the document is loaded
//    in an off-screen iframe and printed from here. We keep the frame alive until
//    the browser reports `afterprint`:
//      • Chrome handles one print job per tab at a time — firing the receipt
//        and the kitchen ticket together dropped one of them;
//      • removing the frame while Chrome is still preparing the print (the old
//        code removed it 2s after load) cancels the job.
//    With Chrome started with `--kiosk-printing` this prints without a dialog.

import { call } from "@/lib/api"
import { directPrinterFor, printImageDirect, qzSettings } from "./qz"

const queue = []
let busy = false

const KEEP_AFTER_PRINT_MS = 3000 // let the spooler copy the job before the frame goes
const SAFETY_TIMEOUT_MS = 120000 // never block the queue if afterprint never fires
const SETTLE_MS = 250 // let layout/images settle after load

/**
 * Queue a document for printing.
 * A job with `render(dots)` instead of a document (held orders) resolves to
 * {image} when dots is given, {html} otherwise, or null when there is nothing to print.
 * @param {{doctype?: string, name?: string, format?: string, letterhead?: string, role?: "receipt"|"kitchen", render?: Function}} job
 */
export function printDocument(job) {
  queue.push(job)
  if (!busy) next()
}

export function printviewUrl({ doctype, name, format, letterhead }) {
  const params = new URLSearchParams({ doctype, name })
  if (format) params.set("format", format)
  if (letterhead) params.set("letterhead", letterhead)
  else params.set("no_letterhead", "1")
  return `/printview?${params.toString()}`
}

async function next() {
  const job = queue.shift()
  if (!job) {
    busy = false
    return
  }
  busy = true

  const printer = directPrinterFor(job.role || "receipt")
  if (printer && (job.format || job.render)) {
    try {
      const image = job.render
        ? (await job.render(qzSettings.dots))?.image
        : await call("losand.api.printing.get_print_image", {
            doctype: job.doctype,
            name: job.name,
            print_format: job.format,
            dots: qzSettings.dots,
            letterhead: job.letterhead || null,
          })
      if (image) await printImageDirect(printer, image)
      return next()
    } catch (e) {
      console.error("Direct (QZ Tray) print failed — falling back to the browser", e)
    }
  }
  if (!job.render) return printInBrowser({ src: printviewUrl(job) }, next)
  try {
    const page = await job.render(null)
    if (page?.html) return printInBrowser({ srcdoc: page.html }, next)
  } catch (e) {
    console.error("POS print failed", e)
    job.onError?.(e)
  }
  next()
}

function printInBrowser(source, done) {
  const iframe = document.createElement("iframe")
  iframe.setAttribute("aria-hidden", "true")
  iframe.tabIndex = -1
  // Off-screen but laid out (a display:none frame has no layout to print).
  Object.assign(iframe.style, {
    position: "fixed",
    left: "-10000px",
    top: "0",
    width: "80mm",
    height: "200px",
    border: "0",
  })

  let finished = false
  let safety = 0
  const finish = () => {
    if (finished) return
    finished = true
    clearTimeout(safety)
    setTimeout(() => {
      iframe.remove()
      done()
    }, KEEP_AFTER_PRINT_MS)
  }

  iframe.addEventListener(
    "load",
    () => {
      const win = iframe.contentWindow
      if (!win) return finish()
      win.addEventListener("afterprint", finish)
      safety = setTimeout(finish, SAFETY_TIMEOUT_MS)
      // Wait for the receipt's font (Tajawal) — printing before it loads would
      // fall back to a system font.
      const fontsReady = win.document.fonts?.ready || Promise.resolve()
      Promise.race([fontsReady, new Promise((r) => setTimeout(r, 3000))]).then(() =>
        setTimeout(() => {
          try {
            win.focus()
            win.print() // blocks until the dialog closes / the kiosk job is sent
          } catch (e) {
            console.error("POS print failed", e)
            finish()
          }
        }, SETTLE_MS),
      )
    },
    { once: true },
  )

  Object.assign(iframe, source)
  document.body.appendChild(iframe)
}
