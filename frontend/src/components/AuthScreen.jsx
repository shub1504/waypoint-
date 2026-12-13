import { useEffect, useState } from "react";
import { supabase, supabaseConfigured } from "../supabase.js";
import Logo from "./Logo.jsx";

export default function AuthScreen() {
  const [email, setEmail] = useState("");
  const [otp, setOtp] = useState("");
  const [sent, setSent] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  useEffect(() => {
    if (cooldown <= 0) return;
    const t = setTimeout(() => setCooldown((c) => Math.max(0, c - 1)), 1000);
    return () => clearTimeout(t);
  }, [cooldown]);

  const cleanEmail = email.trim().toLowerCase();
  const emailValid = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(cleanEmail);

  async function sendOtp(e) {
    e.preventDefault();
    if (!supabase || !emailValid || busy || cooldown > 0) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const { error: err } = await supabase.auth.signInWithOtp({
        email: cleanEmail,
        options: { shouldCreateUser: true },
      });
      if (err) throw err;
      setSent(true);
      setCooldown(60);
      setMessage("Check your inbox for the 6-digit verification code.");
    } catch (err) {
      setError(err.message || "Could not send verification code.");
    } finally {
      setBusy(false);
    }
  }

  async function verifyOtp(e) {
    e.preventDefault();
    if (!supabase || !emailValid || otp.length !== 6 || busy) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const { error: err } = await supabase.auth.verifyOtp({
        email: cleanEmail,
        token: otp,
        type: "email",
      });
      if (err) throw err;
    } catch (err) {
      setError(err.message || "Invalid or expired code.");
    } finally {
      setBusy(false);
    }
  }

  async function signInWithGoogle() {
    if (!supabase || busy) return;
    setBusy(true);
    setError("");
    try {
      const { error: err } = await supabase.auth.signInWithOAuth({
        provider: "google",
        options: { redirectTo: window.location.origin },
      });
      if (err) throw err;
    } catch (err) {
      setError(err.message || "Google sign-in could not start.");
      setBusy(false);
    }
  }

  return (
    <main className="auth-shell">
      <section className="auth-card" aria-label="Sign in to Waypoint">
        <div className="auth-brand">
          <Logo size={34} />
          <div>
            <h1>Waypoint</h1>
            <p className="sub">Autonomous travel-disruption concierge</p>
          </div>
        </div>

        {!supabaseConfigured ? (
          <div className="auth-alert err" role="alert">
            Supabase Auth is not configured in frontend/.env (missing VITE_SUPABASE_URL or VITE_SUPABASE_ANON_KEY).
          </div>
        ) : (
          <>
            <button
              type="button"
              className="btn auth-google"
              onClick={signInWithGoogle}
              disabled={busy}
            >
              Continue with Google
            </button>

            <div className="auth-divider"><span>or sign in with email</span></div>

            <form onSubmit={sent ? verifyOtp : sendOtp} className="auth-form">
              <label>
                Email address
                <input
                  className="text"
                  type="email"
                  value={email}
                  onChange={(e) => {
                    setEmail(e.target.value);
                    if (sent) {
                      setSent(false);
                      setOtp("");
                      setMessage("");
                    }
                  }}
                  placeholder="you@example.com"
                  autoComplete="email"
                  required
                />
              </label>

              {sent && (
                <label>
                  6-digit verification code
                  <input
                    className="text"
                    type="text"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    maxLength={6}
                    value={otp}
                    onChange={(e) => setOtp(e.target.value.replace(/\D/g, "").slice(0, 6))}
                    placeholder="123456"
                    autoFocus
                    required
                  />
                </label>
              )}

              {message && <p className="auth-alert ok" role="status">{message}</p>}
              {error && <p className="auth-alert err" role="alert">{error}</p>}

              {!sent ? (
                <button className="btn primary" type="submit" disabled={!emailValid || busy}>
                  {busy ? "Sending code..." : "Send email OTP"}
                </button>
              ) : (
                <div className="auth-actions">
                  <button className="btn primary" type="submit" disabled={otp.length !== 6 || busy}>
                    {busy ? "Verifying..." : "Verify & sign in"}
                  </button>
                  <button
                    type="button"
                    className="btn"
                    onClick={sendOtp}
                    disabled={busy || cooldown > 0}
                  >
                    {cooldown > 0 ? `Resend in ${cooldown}s` : "Resend code"}
                  </button>
                </div>
              )}
            </form>
          </>
        )}
      </section>
    </main>
  );
}
