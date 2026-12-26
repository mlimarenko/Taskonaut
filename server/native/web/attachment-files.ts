import { InterfaceError } from "./i18n"

export const MAX_ATTACHMENTS = 8
export const MAX_FILE_BYTES = 20 * 1024 * 1024

export function isInlineImage(mediaType: string): boolean {
  return ["image/png", "image/jpeg", "image/gif", "image/webp"].includes(mediaType)
}

export function attachmentError(files: Pick<File, "name" | "size" | "type">[], count: number): InterfaceError | undefined {
  if (count + files.length > MAX_ATTACHMENTS) return new InterfaceError('chat.attachLimit')
  for (const file of files) {
    if (file.size > MAX_FILE_BYTES) {
      return file.name ? new InterfaceError('chat.fileTooLarge', { name: file.name }) : new InterfaceError('chat.unnamedFileTooLarge')
    }
  }
}

export function isFileDrag(transfer: Pick<DataTransfer, "types">): boolean {
  return Array.from(transfer.types).includes("Files")
}

export function droppedFiles(transfer: Pick<DataTransfer, "files" | "items">): File[] {
  if (Array.from(transfer.items).some(item => item.kind === "file" && item.webkitGetAsEntry?.()?.isDirectory)) {
    throw new InterfaceError('chat.dropFolder')
  }
  const files = Array.from(transfer.files)
  if (!files.length) throw new InterfaceError('chat.dropUnreadable')
  return files
}

export function pastedImages(clipboard: Pick<DataTransfer, "items" | "files">): File[] {
  const files = Array.from(clipboard.items ?? [])
    .filter(item => item.kind === "file" && item.type.startsWith("image/"))
    .map(item => item.getAsFile()).filter((file): file is File => file !== null)
  return files.length ? files : Array.from(clipboard.files ?? []).filter(file => file.type.startsWith("image/"))
}

type PasteEvent = {
  clipboardData: Pick<DataTransfer, "items" | "files"> & Pick<DataTransfer, "getData">
  preventDefault(): void
}

export function receiveImagePaste(event: PasteEvent, add: (files: File[]) => unknown): boolean {
  const files = pastedImages(event.clipboardData)
  if (!files.length) return false
  // Keep mixed clipboard text for the Lexical composer; suppress only a paste
  // that has no text to insert.
  if (!event.clipboardData.getData("text/plain")) event.preventDefault()
  add(files)
  return true
}

type DropEvent = {
  dataTransfer: DataTransfer
  preventDefault(): void
  stopPropagation(): void
}

export function receiveFileDrop(
  event: DropEvent, add: (files: File[]) => Promise<void>, onError: (message: unknown) => void, disabled: boolean,
): boolean {
  if (!isFileDrag(event.dataTransfer)) return false
  event.preventDefault(); event.stopPropagation()
  if (disabled) {
    onError(new InterfaceError('chat.dropBusy'))
    return true
  }
  try { void add(droppedFiles(event.dataTransfer)).catch(error => onError(error)) }
  catch (error) { onError(error) }
  return true
}
