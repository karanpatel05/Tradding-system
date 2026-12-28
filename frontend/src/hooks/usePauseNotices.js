import { useSyncExternalStore } from "react";
import { readNotices, readWaiting, subscribeNotices, withUnsavedPause } from "../components/pauseNotice.js";

// A strategy's row with a pause that couldn't be saved taken into account.
export const useShown = (s) => withUnsavedPause(s, useSyncExternalStore(subscribeNotices, readNotices, readNotices));

// Whether this strategy's pause is still waiting for its answer, on whatever page it was asked.
export const usePauseWaiting = (key) => Boolean(useSyncExternalStore(subscribeNotices, readWaiting, readWaiting)[key]);
