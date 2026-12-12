import { useState } from "react";
import { post } from "../api.js";
import { useUI } from "../ui.js";

function Choice({ label, value, options, onChange, disabled = false }) {
  return (
    <div className="seg" role="radiogroup" aria-label={label}>
      {options.map((o) => (
        <button
          type="button"
          key={o}
          role="radio"
          aria-checked={value === o}
          className={value === o ? "on" : ""}
          disabled={disabled}
          onClick={() => onChange(o)}
        >
          {o}
        </button>
      ))}
    </div>
  );
}

/** Dev-only helper: adds a local demo member with a starter trip (only works when APP_ENV=development). */
export default function AddAccount() {
  const ui = useUI();
  const [f, setF] = useState({
    name: "",
    email: "",
    phone: "",
    home_city: "Delhi",
    budget_level: "medium",
    alert_channel: "Push",
  });
  const [busy, setBusy] = useState(false);

  const set = (key) => (e) => setF((c) => ({ ...c, [key]: e.target.value }));
  const email = f.email.trim().toLowerCase();
  const emailValid = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email);
  const ok = Boolean(f.name.trim() && emailValid);

  const submit = async (e) => {
    e.preventDefault();
    if (!ok || busy) return;
    setBusy(true);
    try {
      const m = await post("/api/members", { ...f, email });
      ui.setMembers((members) => (members.some((x) => x.id === m.id) ? members : [...members, m]));
      ui.setMemberId(m.id);
      ui.closeSheet();
      ui.go("home");
      ui.toast(`Welcome, ${m.name.split(" ")[0]}! Your dev starter trip is ready.`);
    } catch (err) {
      ui.toast(err.message || "Unable to create dev account.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="addform" onSubmit={submit}>
      <label>Full name<input className="text" value={f.name} onChange={set("name")} autoFocus required /></label>
      <label>Email<input className="text" type="email" value={f.email} onChange={set("email")} required /></label>
      <label>Phone<input className="text" type="tel" value={f.phone} onChange={set("phone")} /></label>
      <label>Home city<input className="text" value={f.home_city} onChange={set("home_city")} /></label>
      <div>
        <span className="lab">Budget comfort</span>
        <Choice label="Budget comfort" value={f.budget_level} options={["low", "medium", "high"]}
          onChange={(v) => setF((c) => ({ ...c, budget_level: v }))} />
      </div>
      <div>
        <span className="lab">Alert me by</span>
        <Choice label="Alert channel" value={f.alert_channel} options={["Push", "SMS", "Email"]}
          onChange={(v) => setF((c) => ({ ...c, alert_channel: v }))} />
      </div>
      <p className="sub">Dev mode only: adds a starter trip (flight, hotel, train) for demo testing.</p>
      <button className="btn primary" type="submit" disabled={!ok || busy}>
        {busy ? "Creating..." : "Create dev account"}
      </button>
    </form>
  );
}
