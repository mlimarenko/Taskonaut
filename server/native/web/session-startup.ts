import { useEffect, useState, type Dispatch, type SetStateAction } from "react"
import { setAuthority } from "./api"
import { getMe, type Me } from "./generated/api"
import { transientReadFailure } from "./polling"
import { useResource } from "./settings-state"

/**
 * Restore the signed-in session through the shared read recovery. While `/api/me`
 * has only failed transiently the caller keeps opening the workspace instead of
 * revealing sign-in; a definitive outcome settles the screen once.
 */
export function useSessionStartup(): { me: Me | null; setMe: Dispatch<SetStateAction<Me | null>>; ready: boolean } {
  const startup = useResource<Me>("/me", signal => getMe({ signal }).then(({ data }) => data))
  const [me, setMe] = useState<Me | null>(null)
  const [ready, setReady] = useState(false)
  useEffect(() => {
    if (startup.data) {
      setAuthority(startup.data)
      setMe(startup.data)
      setReady(true)
      return
    }
    if (startup.reason !== null && !transientReadFailure(startup.reason)) setReady(true)
  }, [startup.data, startup.reason])
  return { me, setMe, ready }
}
