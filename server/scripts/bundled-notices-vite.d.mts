import type { Plugin } from "vite"

export const noticesFileName: string
export function bundledNotices(options?: { inventoryRoot?: string }): Plugin
export function cssImportSpecifier(params: string): string
