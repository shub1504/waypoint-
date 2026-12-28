//App.jsx
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { get, inr, post, setAuthHeaderProvider, setWsAuthProvider } from "./api.js";
import { useLive } from "./live.js";
import { useMedia } from "./useMedia.js";
import { supabase } from "./supabase.js";
import { UI } from "./ui.js";
import { Icon } from "./components/Icons.jsx";
import Home from "./components/Home.jsx";
import Explore from "./components/Explore.jsx";
import Chat from "./components/Chat.jsx";
import Profile from "./components/Profile.jsx";
import DemoPanel from "./components/DemoPanel.jsx";
import Avatar from "./components/Avatar.jsx";
import Logo from "./components/Logo.jsx";
import AddAccount from "./components/AddAccount.jsx";
import AuthScreen from "./components/AuthScreen.jsx";
import { TripSheet } from "./components/TripCard.jsx";

const TABS = [
  { id: "home", label: "Home", icon: "home" },
  { id: "explore", label: "Explore", icon: "compass" },
  { id: "chat", label: "Chat", icon: "chat" },
  { id: "profile", label: "Profile", icon: "user" },
];

function loadDevMember() {
  try { return localStorage.getItem("wp_member") || "M001"; } catch { return "M001"; }
}

export default function App() {
  const desktop = useMedia("(min-width: 900px)"); // laptop layout: sidebar + centred feed
  const rail = useMedia("(min-width: 1180px)");   // wide laptop: right column + labelled sidebar
  const [tab, setTab] = useState("home");
  const [authConfig, setAuthConfig] = useState({ loaded: false, devMode: false });
  const [sessionReady, setSessionReady] = useState(!supabase);
  const [session, setSession] = useState(null);
  const [authUser, setAuthUser] = useState(null);
  const [devMemberId, setDevMemberIdRaw] = useState(loadDevMember);
  const [sheet, setSheet] = useState(null);
  const [toastMsg, setToastMsg] = useState(null);
  const [unread, setUnread] = useState({ home: 0, chat: 0 });
  const [exploreTarget, setExploreTarget] = useState(null);
  const screen = useRef(null);

  const signedIn = Boolean(session?.access_token);
  const canSwitchDemo = authConfig.devMode && !signedIn;
  const memberId = signedIn ? (authUser?.id || "") : (authConfig.devMode ? devMemberId : "");

  useEffect(() => {
    get("/api/auth/config")
      .then((c) => setAuthConfig({ loaded: true, devMode: Boolean(c?.dev_mode) }))
      .catch(() => setAuthConfig({ loaded: true, devMode: false }));
  }, []);

  useEffect(() => {
    if (!supabase) {
      setSessionReady(true);
      return;
    }
    let active = true;
    supabase.auth.getSession().then(({ data }) => {
      if (!active) return;
      setSession(data?.session || null);
      setSessionReady(true);
    });
    const { data: sub } = supabase.auth.onAuthStateChange((_evt, nextSession) => {
      setSession(nextSession || null);
      if (!nextSession) setAuthUser(null);
    });
    return () => {
      active = false;
      sub?.subscription?.unsubscribe();
    };
  }, []);

  useEffect(() => {
    setAuthHeaderProvider(() => {
      if (session?.access_token) {
        return { Authorization: `Bearer ${session.access_token}` };
      }
      if (authConfig.devMode) {
        return { "X-Dev-Member-Id": devMemberId };
      }
      return {};
    });
    setWsAuthProvider(() => {
      if (session?.access_token) {
        return { type: "auth", token: session.access_token };
      }
      if (authConfig.devMode) {
        return { type: "auth", dev_member_id: devMemberId };
      }
      return null;
    });
  }, [session, authConfig.devMode, devMemberId]);

  const toast = useCallback((text, action) => setToastMsg({ text, action, n: Date.now() }), []);
  useEffect(() => {
    if (!toastMsg) return;
    const t = setTimeout(() => setToastMsg(null), toastMsg.action ? 7000 : 4000);
    return () => clearTimeout(t);
  }, [toastMsg]);

  useEffect(() => {
    if (!session?.access_token) {
      setAuthUser(null);
      return;
    }
    let cancelled = false;
    get("/api/auth/me")
      .then((m) => {
        if (cancelled) return;
        setAuthUser(m);
        if (m.is_new) {
          toast(`Welcome to Waypoint, ${m.name.split(" ")[0]}!`);
        }
      })
      .catch((err) => {
        if (cancelled) return;
        toast(err.message || "Could not verify your session.");
        // Clear stale/unverifiable Supabase session so the app doesn't hang on "Loading Waypoint..."
        supabase?.auth?.signOut().catch(() => {});
        setSession(null);
        setAuthUser(null);
      });
    return () => { cancelled = true; };
  }, [session?.access_token, toast]);

  const setMemberId = useCallback((id) => {
    if (!canSwitchDemo) return;
    setDevMemberIdRaw(id);
    try { localStorage.setItem("wp_member", id); } catch { /* private mode: fine */ }
  }, [canSwitchDemo]);

  const signOut = useCallback(async () => {
    setSheet(null);
    if (supabase) await supabase.auth.signOut();
    setAuthUser(null);
    setSession(null);
    setTab("home");
  }, []);

  // refs so the WebSocket callback always sees the current tab/member without reconnecting
  const live = useRef({});
  const onNewDecision = useCallback((d) => {
    const { tab, memberId, members, canSwitchDemo } = live.current;
    if (d.member_id !== memberId) {
      if (!canSwitchDemo) return;
      const m = (members || []).find((x) => x.id === d.member_id);
      toast(`${m ? m.name.split(" ")[0] : d.member_id} has a new alert`, { label: "View", run: () => setMemberId(d.member_id) });
      return;
    }
    toast(d.notification);
    setUnread((u) => ({ home: tab === "home" ? 0 : u.home + 1, chat: tab === "chat" ? 0 : u.chat + 1 }));
  }, [toast, setMemberId]);

  const liveEnabled = authConfig.loaded && sessionReady && (signedIn ? Boolean(authUser?.id) : authConfig.devMode);
  const scopeKey = signedIn ? (authUser?.id || "") : (authConfig.devMode ? `dev:${devMemberId}` : "");
  const data = useLive(onNewDecision, liveEnabled, scopeKey);
  live.current = { tab, memberId, members: data.members, canSwitchDemo };

  const go = useCallback((id, params) => {
    setTab(id);
    setExploreTarget(params || null);
    setUnread((u) => (id === "home" || id === "chat" ? { ...u, [id]: 0 } : u));
    if (screen.current) screen.current.scrollTop = 0;
  }, []);



  // PayPal sends the member back here after the consent screen
  const returned = useRef(false);
  useEffect(() => {
    if (!liveEnabled || !memberId || returned.current) return;
    const path = window.location.pathname;
    if (path !== "/payment/vault-success" && path !== "/payment/vault-cancel") return;
    returned.current = true;
    const setupId = new URLSearchParams(window.location.search).get("approval_token_id");
    window.history.replaceState({}, "", "/"); // no PayPal ids left in the address bar
    go("profile");
    if (path === "/payment/vault-cancel" || !setupId) {
      toast("PayPal was not saved. You can try again from Profile.");
      return;
    }
    post(`/api/members/${memberId}/paypal/complete`, { setup_id: setupId })
      .then(() => {
        toast("PayPal saved. Waypoint can now rebook within your limit.");
        window.dispatchEvent(new Event("paypal-saved"));
      })
      .catch((e) => toast(e.message));
  }, [liveEnabled, go, toast, memberId]);

  // PayPal checkout return: authorize the approved order (do not capture).
  const checkoutReturned = useRef(false);
  useEffect(() => {
    if (!liveEnabled || !memberId) return;
    const path = window.location.pathname;
    if (path !== "/payment/success" && path !== "/payment/cancel") return;
    if (checkoutReturned.current) return;
    checkoutReturned.current = true;

    const orderId = new URLSearchParams(window.location.search).get("token");
    window.history.replaceState({}, "", "/");
    go("profile");

    if (path === "/payment/cancel" || !orderId) {
      toast("PayPal checkout was cancelled. No payment was captured.");
      return;
    }

    post("/api/payments/authorize-by-order", { order_id: orderId })
      .then(() => {
        toast("PayPal payment authorized. The amount is on hold, not captured.");
        window.dispatchEvent(new Event("payment-updated"));
      })
      .catch((e) => toast(e.message || "Payment authorization failed."));
  }, [liveEnabled, memberId, go, toast]);


  const openSheet = useCallback((title, node) => setSheet({ title, node }), []);
  const closeSheet = useCallback(() => setSheet(null), []);
  const me = data.members.find((m) => m.id === memberId) || (signedIn ? authUser : null);

  const openAccounts = useCallback(
    () => {
      if (!canSwitchDemo) return;
      setSheet({
        title: "Switch account",
        node: (
          <ul className="accounts">
            {data.members.map((m) => (
              <li key={m.id}>
                <button onClick={() => { setMemberId(m.id); setSheet(null); }} aria-current={m.id === memberId}>
                  <Avatar m={m} />
                  <span><b>{m.name}</b><small>{m.budget_level} budget · {m.home_city}</small></span>
                  {m.id === memberId && <Icon name="check" size={18} />}
                </button>
              </li>
            ))}
            <li>
              <button className="addrow" onClick={() => setSheet({ title: "Add account", node: <AddAccount /> })}>
                <span className="avatar">+</span><span><b>Add account</b><small>New member with a starter trip</small></span>
              </button>
            </li>
          </ul>
        ),
      });
    },
    [canSwitchDemo, data.members, memberId, setMemberId]
  );
  const openDemo = useCallback(() => {
    if (authConfig.devMode) setSheet({ title: "Demo controls", node: <DemoPanel /> });
  }, [authConfig.devMode]);

  const ctx = useMemo(
    () => ({
      ...data,
      memberId,
      setMemberId,
      openSheet,
      closeSheet,
      toast,
      go,
      exploreTarget,
      openDemo,
      openAccounts,
      desktop,
      devMode: authConfig.devMode,
      canSwitchDemo,
      signedIn,
      signOut,
    }),
    [data, memberId, setMemberId, openSheet, closeSheet, toast, go, exploreTarget, openDemo, openAccounts, desktop, authConfig.devMode, canSwitchDemo, signedIn, signOut]
  );

  useEffect(() => {
    const onKey = (e) => e.key === "Escape" && setSheet(null);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  if (!authConfig.loaded || !sessionReady || (signedIn && !authUser)) {
    return (
      <main className="auth-shell">
        <div className="auth-card auth-loading">Loading Waypoint...</div>
      </main>
    );
  }

  if (!authConfig.devMode && !signedIn) {
    return <AuthScreen />;
  }

  const myTrips = data.trips.filter((t) => t.member.id === memberId);
  const others = canSwitchDemo ? data.members.filter((m) => m.id !== memberId) : [];
  return (
    <UI.Provider value={ctx}>
      <div className={"app " + (desktop ? "desk" : "mob")}>
        {desktop && (
          <aside className="side" aria-label="Main">
            <div className="brandmark"><Logo size={30} /><b>Waypoint</b></div>
            {TABS.map((t) => (
              <button key={t.id} className={"nav " + (tab === t.id ? "on" : "")} onClick={() => go(t.id)} aria-label={t.label} aria-current={tab === t.id ? "page" : undefined}>
                {t.id === "profile" && me ? <Avatar m={me} cls="xs" /> : <Icon name={t.icon} size={26} />}
                <span className="lbl">{t.label}</span>
                {unread[t.id] > 0 && <i className="badge">{unread[t.id]}</i>}
              </button>
            ))}
            <div className="grow" />
            {authConfig.devMode && !rail && (
              <button className="nav" onClick={openDemo} aria-label="Demo controls"><Icon name="flask" size={26} /><span className="lbl">Demo controls</span></button>
            )}
            {canSwitchDemo && (
              <button className="nav" onClick={openAccounts} aria-label="Switch account"><Icon name="swap" size={26} /><span className="lbl">Switch account</span></button>
            )}
            {signedIn && (
              <button className="nav" onClick={signOut} aria-label="Sign out"><Icon name="close" size={26} /><span className="lbl">Sign out</span></button>
            )}
          </aside>
        )}

        <div className="main">
          {!desktop && (
            <header className="topbar">
              <div className="brandmark"><Logo size={30} /><b>Waypoint</b></div>
              <div className="tools">
                {authConfig.devMode && (
                  <button className="icon flask" onClick={openDemo} aria-label="Demo controls"><Icon name="flask" size={22} /></button>
                )}
                {canSwitchDemo ? (
                  <Avatar tag="button" m={me} cls="sm" onClick={openAccounts} aria-label={`Account: ${me ? me.name : ""}. Switch account`} />
                ) : (
                  <Avatar tag="button" m={me} cls="sm" onClick={() => go("profile")} aria-label={`Account: ${me ? me.name : ""}`} />
                )}
              </div>
            </header>
          )}

          <main className={"screen" + (tab === "chat" ? " noscroll" : "")} ref={screen}>
            <AnimatePresence mode="wait">
  <motion.div
    key={tab}
    className={"col " + tab}
    initial={{ opacity: 0, y: 16, scale: 0.99 }}
    animate={{ opacity: 1, y: 0, scale: 1 }}
    exit={{ opacity: 0, y: -10, scale: 0.99 }}
    transition={{ duration: 0.28, ease: [0.22, 1, 0.36, 1] }}
  >
    {tab === "home" && <Home />}
    {tab === "explore" && <Explore />}
    {tab === "chat" && <Chat />}
    {tab === "profile" && <Profile />}
  </motion.div>
</AnimatePresence>
          </main>

          {!desktop && (
            <nav className="tabbar" aria-label="Main">
              {TABS.map((t) => (
                <button key={t.id} className={tab === t.id ? "on" : ""} onClick={() => go(t.id)} aria-label={t.label} aria-current={tab === t.id ? "page" : undefined}>
                  {t.id === "profile" && me ? <Avatar m={me} cls="xs" /> : <Icon name={t.icon} size={26} fill={false} />}
                  <small>{t.label}</small>
                  {unread[t.id] > 0 && <i className="badge">{unread[t.id]}</i>}
                </button>
              ))}
            </nav>
          )}
        </div>

        {rail && (
          <aside className="rail" aria-label="Account and demo">
            {me && (
              <div className="racct">
                <Avatar m={me} cls="lg" />
                <div><b>{me.name}</b><small>{me.email}</small></div>
                {canSwitchDemo && <button className="link" onClick={openAccounts}>Switch</button>}
              </div>
            )}

            <h4 className="rh">Your trips</h4>
            {myTrips.map((t) => (
              <button key={t.id} className="rrow" onClick={() => openSheet(t.title, <TripSheet trip={t} />)}>
                <span className="avatar"><Icon name={t.bookings.some((b) => b.kind === "TRAIN") ? "train" : "plane"} size={20} /></span>
                <span><b>{t.title}</b><small>{inr(t.spent)} of {inr(t.envelope)}</small></span>
                <span className="go"><Icon name="arrow" size={18} /></span>
              </button>
            ))}

            {others.length > 0 && <h4 className="rh">Other travellers</h4>}
            {others.map((m) => (
              <div key={m.id} className="rrow static">
                <Avatar m={m} />
                <span><b>{m.name}</b><small>{m.budget_level} budget · {m.home_city}</small></span>
                <button className="link" onClick={() => setMemberId(m.id)}>Switch</button>
              </div>
            ))}

            {authConfig.devMode && <div className="rdemo"><DemoPanel /></div>}
          </aside>
        )}

        {toastMsg && (
          <div className="toast" role="status" key={toastMsg.n}>
            <span>{toastMsg.text}</span>
            {toastMsg.action && <button onClick={() => { toastMsg.action.run(); setToastMsg(null); }}>{toastMsg.action.label}</button>}
          </div>
        )}

        {sheet && (
          <div className="overlay" onClick={closeSheet}>
            <div className="sheet" role="dialog" aria-modal="true" aria-label={sheet.title} onClick={(e) => e.stopPropagation()}>
              <div className="grab" />
              <div className="shead"><h3>{sheet.title}</h3><button className="icon" onClick={closeSheet} aria-label="Close"><Icon name="close" size={20} /></button></div>
              <div className="sbody">{sheet.node}</div>
            </div>
          </div>
        )}
      </div>
    </UI.Provider>
  );
}





