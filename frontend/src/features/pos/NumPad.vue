<script setup>
// On-screen number pad: many POS touch panels never raise an OS keyboard.
const KEYS = ["7", "8", "9", "4", "5", "6", "1", "2", "3", ".", "0", "⌫"]
defineEmits(["key"])
</script>

<template>
  <!-- mousedown.prevent keeps focus on the field being typed into -->
  <div dir="ltr" data-no-drag-scroll class="grid grid-cols-3 gap-2" @mousedown.prevent>
    <button v-for="k in KEYS" :key="k" type="button" @click="$emit('key', k)" class="pos-btn bg-pos-canvas border border-pos-border rounded-xl min-h-[56px] text-xl font-extrabold text-gray-800">
      {{ k }}
    </button>
    <button type="button" @click="$emit('key', 'C')" class="pos-btn col-span-3 bg-pos-canvas border border-pos-border rounded-xl min-h-[44px] text-sm font-extrabold text-pos-danger">
      مسح
    </button>
  </div>
</template>
