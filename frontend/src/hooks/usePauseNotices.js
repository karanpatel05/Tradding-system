import { useSyncExternalStore } from "react";
import { readNotices, subscribeNotices, withUnsavedPause } from "../components/pauseNotice.js";

// A strategy's row with a pause that couldn't be saved taken into account.
export const useShown = (s) => withUnsavedPause(s, useSyncExternalStore(subscribeNotices, readNotices, readNotices));
