import type { SessionFolderView, SessionSummary } from "./generated/api"

/** The created summary must prove an empty owner-private web chat saved in the requested folder. */
export function folderChatConfirmed(
  session: SessionSummary,
  folder: SessionFolderView,
  userId: string,
): boolean {
  return Boolean(session.id) && session.owner_id === userId &&
    session.visibility === "private" && session.surface === "web" &&
    !session.archived && !session.deleted && session.folder === folder.name &&
    session.active_turn === null
}
