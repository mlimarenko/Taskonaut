import type { NewSession, SessionFolderView, SessionSummary } from "./generated/api"

export function folderChatConfirmed(
  session: SessionSummary,
  folder: SessionFolderView,
  userId: string,
  visibility: NonNullable<NewSession["visibility"]>,
): boolean {
  return Boolean(session.id) && session.owner_id === userId &&
    session.visibility === visibility && session.surface === "web" &&
    !session.archived && !session.deleted && session.folder === folder.name &&
    session.active_turn === null
}
