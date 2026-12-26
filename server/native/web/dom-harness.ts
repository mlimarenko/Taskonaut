import { registerHooks } from "node:module"
import type { ReactNode } from "react"
import { JSDOM } from "jsdom"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    return nextLoad(url, context)
  },
})

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

export type MountedDom = {
  window: JSDOM["window"]
  document: Document
  container: HTMLElement
  render: (element: unknown) => Promise<void>
  act: <T>(callback: () => T | Promise<T>) => Promise<T>
  settle: () => Promise<void>
}

function mediaMatches(query: string, viewportWidth: number): boolean {
  const max = query.match(/\(max-width:\s*(\d+)px\)/)
  const min = query.match(/\(min-width:\s*(\d+)px\)/)
  if (!max && !min) return false
  if (max && viewportWidth > Number(max[1])) return false
  if (min && viewportWidth < Number(min[1])) return false
  return true
}

/** Run one mounted React test with isolated DOM globals and deterministic async settling. */
export async function withMountedDom<T>(
  viewportWidth: number,
  run: (dom: MountedDom) => Promise<T>,
): Promise<T> {
  const dom = new JSDOM("<!doctype html><html><body><div id='root'></div></body></html>", {
    url: "https://taskonaut.test/",
    pretendToBeVisual: true,
  })
  const { window } = dom
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: viewportWidth })
  if (!window.PointerEvent) Object.assign(window, { PointerEvent: window.MouseEvent })
  Object.assign(window, {
    matchMedia: (query: string) => ({
      matches: mediaMatches(query, viewportWidth),
      media: query,
      onchange: null,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
      dispatchEvent() { return false },
    }),
  })
  if (!window.ResizeObserver) Object.assign(window, { ResizeObserver: ResizeObserverStub })
  Object.assign(window.Element.prototype, {
    hasPointerCapture: () => false,
    setPointerCapture() {},
    releasePointerCapture() {},
    scrollIntoView() {},
    getClientRects(this: Element) {
      return this.isConnected ? [new window.DOMRect(0, 0, 160, 32)] : []
    },
  })

  const keys = [
    "window", "document", "navigator", "HTMLElement", "HTMLFormElement", "HTMLInputElement", "HTMLButtonElement",
    "HTMLTextAreaElement", "HTMLDivElement", "HTMLSpanElement", "HTMLAnchorElement", "Element", "Node",
    "NodeFilter", "NodeList", "HTMLCollection", "Text", "DocumentFragment", "ShadowRoot", "SVGElement",
    "EventTarget", "Event", "UIEvent", "KeyboardEvent", "MouseEvent", "PointerEvent", "InputEvent", "FocusEvent",
    "CustomEvent", "MutationObserver", "getComputedStyle", "requestAnimationFrame",
    "cancelAnimationFrame", "localStorage", "sessionStorage", "DOMRect", "DOMTokenList",
    "CSSStyleDeclaration", "ResizeObserver", "matchMedia", "PopStateEvent", "history", "location",
  ] as const
  const previous = new Map<string, PropertyDescriptor | undefined>()
  for (const key of keys) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key))
    const value = key === "window" ? window : (window as unknown as Record<string, unknown>)[key]
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true })
  }
  ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

  const React = await import("react")
  const { createRoot } = await import("react-dom/client")
  const container = document.getElementById("root")
  if (!container) throw new Error("DOM harness requires a root container")
  const root = createRoot(container)
  const act = <A,>(callback: () => A | Promise<A>) => React.act(async () => await callback()) as Promise<A>
  const settle = () => act(async () => {
    await new Promise(resolve => setTimeout(resolve, 20))
  })

  let rendered = false
  const render = async (element: unknown) => {
    rendered = true
    await act(async () => {
      root.render(element as ReactNode)
    })
  }

  try {
    return await run({ window, document, container, render, act, settle })
  } finally {
    try {
      if (rendered) await act(async () => { root.unmount() })
    } finally {
      for (const [key, descriptor] of previous) {
        if (descriptor) Object.defineProperty(globalThis, key, descriptor)
        else delete (globalThis as Record<string, unknown>)[key]
      }
      window.close()
    }
  }
}
