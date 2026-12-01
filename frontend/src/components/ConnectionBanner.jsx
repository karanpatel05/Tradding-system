export default function ConnectionBanner({ auth }) {
  if (!auth || auth.connected) return null;
  return (
    <div className="reconnect-banner">
      ⚡ Tastytrade credentials not verified — check TT_PROVIDER_SECRET / TT_REFRESH_TOKEN in backend/.env.
    </div>
  );
}
