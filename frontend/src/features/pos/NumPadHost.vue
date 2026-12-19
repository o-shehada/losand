<script setup>
// One floating pad for every number box in the POS, so screens need no wiring:
// touching a `.pos-root input[type=number]` opens it, and it types into that box.
import { onMounted, onBeforeUnmount, shallowRef, ref } from "vue"
import NumPad from "./NumPad.vue"
import { cleanAmount, padKey } from "./cartMath"

const target = shallowRef(null)
const side = ref("left") // docked opposite the box, so it doesn't cover it
let fresh = true // the next pad key replaces the value instead of appending

const match = (el) => el?.matches?.(".pos-root input[type=number], .pos-root input[data-numpad]") && !el.disabled && !el.readOnly

// A number input can't hold "12." while typing, and raises the OS keyboard.
// v-model.number keeps casting to a number after the type changes.
function prepare(el) {
  el.dataset.numpad = ""
  el.type = "text"
  el.inputMode = "none"
}
function onPointerDown(e) {
  if (match(e.target)) prepare(e.target) // before focus, so no OS keyboard
}
function onFocusIn(e) {
  if (!match(e.target)) return
  prepare(e.target)
  const box = e.target.getBoundingClientRect()
  side.value = box.left + box.width / 2 < window.innerWidth / 2 ? "right" : "left"
  target.value = e.target
  fresh = true
}
function onFocusOut(e) {
  if (e.target === target.value) target.value = null
}
// Physical keyboard: runs before v-model reads the value.
function onInput(e) {
  if (e.target.dataset?.numpad === undefined || !e.isTrusted) return
  e.target.value = cleanAmount(e.target.value, 3)
  fresh = false
}
function press(key) {
  const el = target.value
  if (!el?.isConnected) return (target.value = null)
  el.value = key === "C" ? "" : padKey(el.value, key, fresh, 3)
  fresh = false
  el.dispatchEvent(new Event("input", { bubbles: true }))
}

const listeners = { pointerdown: onPointerDown, focusin: onFocusIn, focusout: onFocusOut, input: onInput }
onMounted(() => Object.entries(listeners).forEach(([type, fn]) => document.addEventListener(type, fn, true)))
onBeforeUnmount(() => Object.entries(listeners).forEach(([type, fn]) => document.removeEventListener(type, fn, true)))
</script>

<template>
  <div
    v-if="target"
    class="pos-root fixed bottom-3 z-[100] w-60 bg-pos-surface border border-pos-border rounded-xl2 shadow-2xl p-2 flex flex-col gap-2"
    :class="side === 'left' ? 'left-3' : 'right-3'"
    @mousedown.prevent
  >
    <NumPad @key="press" />
    <button type="button" @click="target.blur()" class="pos-btn bg-pos-brand text-white text-sm font-extrabold rounded-xl min-h-[44px]">تم</button>
  </div>
</template>
