/** Committed staff profile/lifecycle changes invalidate staff directory views in this window and other tabs. */
const eventName = 'staff-directory-committed';
let channel: BroadcastChannel | undefined;
function changesChannel() {
  if (typeof BroadcastChannel === 'undefined') return undefined;
  return channel ??= new BroadcastChannel(eventName);
}
export function notifyStaffDirectoryChanged(staffId = 0) {
  window.dispatchEvent(new CustomEvent(eventName, { detail: staffId }));
  changesChannel()?.postMessage(staffId);
}
export function subscribeStaffDirectoryChanges(listener: (staffId: number) => void) {
  const local = (event: Event) => listener((event as CustomEvent<number>).detail);
  const remote = (event: MessageEvent<unknown>) => {
    if (typeof event.data === 'number' && Number.isInteger(event.data) && event.data >= 0) listener(event.data);
  };
  window.addEventListener(eventName, local);
  const broadcast = changesChannel();
  broadcast?.addEventListener('message', remote);
  return () => {
    window.removeEventListener(eventName, local);
    broadcast?.removeEventListener('message', remote);
  };
}
