import { reactive } from "vue"
import { checkOpeningShift, getPosConfig } from "@/lib/api"

// POS session state shared by the router and register.
export const pos = reactive({
  config: null, // { pos_profile, company, currency, currency_symbol, price_list, payments, ... }
  shift: null, // open POS Opening Entry, or null
  incoming: 0, // transfers waiting to be received — drives the sidebar badge
  ready: false,
  error: "", // why the POS config could not load (e.g. no assigned POS Profile)
})

export async function ensurePos() {
  if (pos.ready) return
  pos.error = ""
  pos.config = await getPosConfig().catch((e) => {
    pos.error = e.message
    return null
  })
  pos.shift = await checkOpeningShift().catch(() => null)
  pos.ready = !!pos.config // not cached on failure: another user may sign in next
}

export function hasShift() {
  return !!pos.shift
}

export function setShift(shift) {
  pos.shift = shift
}
