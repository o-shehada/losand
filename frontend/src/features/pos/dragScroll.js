// Drag-to-scroll for POS touch screens that report touches as a *mouse*.
//
// Many POS touch panels (single-touch / resistive, or drivers left in "mouse
// mode") send a finger drag as mousedown → mousemove → mouseup. Browsers only
// pan scroll areas for real touch/pen input, so on those panels the item grid
// never scrolls while a real mouse wheel works fine.
//
// This directive is attached once on each `.pos-root`. It uses event
// delegation, so every scroll area and modal inside the POS gets the
// behaviour without per-list wiring:
//   • only `pointerType === "mouse"` is handled — real touch/pen keep the
//     browser's native (smoother) panning;
//   • a drag starts only after a small movement threshold, so taps/clicks
//     still work; the click that ends a drag is swallowed so dragging over a
//     product's "add" button doesn't add it;
//   • the nearest ancestor that can scroll along the drag's axis is moved,
//     followed by a short inertia glide like native touch scrolling;
//   • drags starting in form fields (or `[data-no-drag-scroll]`) are ignored
//     so text selection / caret placement still works there.

const THRESHOLD = 8 // px before a press becomes a drag
const FRICTION = 0.95 // inertia decay per ~16ms frame
const MIN_VELOCITY = 0.02 // px/ms — stop gliding below this
const SKIP = 'input, textarea, select, option, [contenteditable=""], [contenteditable="true"], [data-no-drag-scroll]'

function canScroll(el, axis) {
  const style = getComputedStyle(el)
  if (axis === "y") return /(auto|scroll)/.test(style.overflowY) && el.scrollHeight > el.clientHeight + 1
  return /(auto|scroll)/.test(style.overflowX) && el.scrollWidth > el.clientWidth + 1
}

function findScroller(start, root, axis) {
  for (let el = start; el; el = el.parentElement) {
    if (canScroll(el, axis)) return el
    if (el === root) break
  }
  return null
}

function swallowNextClick() {
  const stop = (e) => {
    e.stopPropagation()
    e.preventDefault()
  }
  window.addEventListener("click", stop, { capture: true, once: true })
  // If the browser fires no click (e.g. pointer released elsewhere), drop the
  // trap so the *next* genuine tap is not eaten.
  setTimeout(() => window.removeEventListener("click", stop, { capture: true }), 0)
}

function attach(root) {
  let drag = null // { x, y, lastX, lastY, target, scroller, axis, samples }
  let glide = 0 // rAF id of the inertia animation

  const stopGlide = () => {
    if (glide) cancelAnimationFrame(glide)
    glide = 0
  }

  const startGlide = (scroller, axis, velocity) => {
    let v = velocity
    let last = performance.now()
    const step = (now) => {
      const dt = Math.min(now - last, 48)
      last = now
      if (axis === "y") scroller.scrollTop -= v * dt
      else scroller.scrollLeft -= v * dt
      v *= Math.pow(FRICTION, dt / 16)
      glide = Math.abs(v) > MIN_VELOCITY ? requestAnimationFrame(step) : 0
    }
    glide = requestAnimationFrame(step)
  }

  const cleanup = () => {
    window.removeEventListener("pointermove", onMove)
    window.removeEventListener("pointerup", onUp)
    window.removeEventListener("pointercancel", onCancel)
    root.classList.remove("pos-drag-scrolling")
    drag = null
  }

  const onDown = (e) => {
    stopGlide()
    if (e.pointerType !== "mouse" || e.button !== 0) return
    if (e.target.closest?.(SKIP)) return
    drag = { x: e.clientX, y: e.clientY, lastX: e.clientX, lastY: e.clientY, target: e.target, scroller: null, axis: null, samples: [] }
    window.addEventListener("pointermove", onMove)
    window.addEventListener("pointerup", onUp)
    window.addEventListener("pointercancel", onCancel)
  }

  const onMove = (e) => {
    if (!drag) return
    if (!drag.scroller) {
      const dx = e.clientX - drag.x
      const dy = e.clientY - drag.y
      if (Math.hypot(dx, dy) < THRESHOLD) return
      const primary = Math.abs(dy) >= Math.abs(dx) ? "y" : "x"
      const secondary = primary === "y" ? "x" : "y"
      let scroller = findScroller(drag.target, root, primary)
      let axis = primary
      if (!scroller) {
        scroller = findScroller(drag.target, root, secondary)
        axis = secondary
      }
      if (!scroller) return cleanup()
      drag.scroller = scroller
      drag.axis = axis
      root.classList.add("pos-drag-scrolling")
      window.getSelection?.()?.removeAllRanges()
    }
    e.preventDefault()
    const delta = drag.axis === "y" ? e.clientY - drag.lastY : e.clientX - drag.lastX
    if (drag.axis === "y") drag.scroller.scrollTop -= delta
    else drag.scroller.scrollLeft -= delta
    drag.lastX = e.clientX
    drag.lastY = e.clientY
    const now = performance.now()
    drag.samples.push({ t: now, d: delta })
    while (drag.samples.length && now - drag.samples[0].t > 100) drag.samples.shift()
  }

  const onUp = () => {
    if (drag?.scroller) {
      swallowNextClick()
      const s = drag.samples
      if (s.length > 1) {
        const span = s[s.length - 1].t - s[0].t || 16
        const dist = s.reduce((sum, p) => sum + p.d, 0)
        const v = dist / span
        if (Math.abs(v) > MIN_VELOCITY * 5) startGlide(drag.scroller, drag.axis, v)
      }
    }
    cleanup()
  }

  const onCancel = () => cleanup()

  // Native HTML5 drag of images/links would steal the gesture (and fire
  // pointercancel) on mouse-mode touch panels. The POS uses no drag-and-drop.
  const onDragStart = (e) => e.preventDefault()

  root.addEventListener("pointerdown", onDown)
  root.addEventListener("dragstart", onDragStart)
  root.addEventListener("wheel", stopGlide, { passive: true })

  return () => {
    stopGlide()
    cleanup()
    root.removeEventListener("pointerdown", onDown)
    root.removeEventListener("dragstart", onDragStart)
    root.removeEventListener("wheel", stopGlide)
  }
}

const detachers = new WeakMap()

export const vDragScroll = {
  mounted(el) {
    detachers.set(el, attach(el))
  },
  unmounted(el) {
    detachers.get(el)?.()
    detachers.delete(el)
  },
}
