import assert from "node:assert/strict"
import test from "node:test"
import { pastedImages, receiveImagePaste } from "./attachment-files"

const image = (name: string) => new File([Uint8Array.of(137, 80, 78, 71)], name, { type: "image/png" })

function clipboard(options: { items?: Array<{ kind: string; type: string; file?: File }>; files?: File[]; text?: string }) {
  return {
    items: (options.items ?? []).map(item => ({ kind: item.kind, type: item.type, getAsFile: () => item.file ?? null })),
    files: options.files ?? [],
    getData: (type: string) => type === "text/plain" ? options.text ?? "" : "",
  } as unknown as Pick<DataTransfer, "items" | "files"> & Pick<DataTransfer, "getData">
}

test("pastedImages reads image items once and ignores clipboard text and non-image files", () => {
  const photo = image("photo.png")
  const doc = new File(["text"], "notes.txt", { type: "text/plain" })
  const files = pastedImages(clipboard({
    items: [{ kind: "string", type: "text/plain" }, { kind: "file", type: "image/png", file: photo }, { kind: "file", type: "text/plain", file: doc }],
    files: [photo, doc],
  }))
  assert.deepEqual(files, [photo])
})

test("pastedImages falls back to files for a file-only clipboard", () => {
  const photo = image("clipboard.png")
  assert.deepEqual(pastedImages(clipboard({ files: [photo] })), [photo])
})

test("receiveImagePaste keeps text in a mixed clipboard and suppresses an image-only paste", () => {
  const calls: File[][] = []
  let prevented = 0
  const add = (files: File[]) => { calls.push(files) }

  const mixed = clipboard({ text: "hello", items: [{ kind: "file", type: "image/png", file: image("one.png") }] })
  assert.equal(receiveImagePaste({ clipboardData: mixed, preventDefault: () => { prevented += 1 } }, add), true)
  assert.equal(prevented, 0)
  assert.equal(calls.length, 1)

  const only = clipboard({ items: [{ kind: "file", type: "image/png", file: image("two.png") }] })
  assert.equal(receiveImagePaste({ clipboardData: only, preventDefault: () => { prevented += 1 } }, add), true)
  assert.equal(prevented, 1)
  assert.equal(calls.length, 2)

  const text = clipboard({ text: "just text" })
  assert.equal(receiveImagePaste({ clipboardData: text, preventDefault: () => { prevented += 1 } }, add), false)
  assert.equal(prevented, 1)
  assert.equal(calls.length, 2)
})
