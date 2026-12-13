import { useEffect, useRef, useState } from "react";
import { inr, post } from "../api.js";
import { useUI } from "../ui.js";

/**
 * Shared "Would you like to rebook?" prompt shown after cancellation,
 * reopened from a cancelled booking, or embedded in a non-auto-rebooked disruption card.
 */
export default function RebookOffer({
  initialOffer,
  bookingId,
  decisionId = null,
  onDone,
  compact = false,
}) {
  const ui = useUI();
  const [offer, setOffer] = useState(initialOffer);
  const [busy, setBusy] = useState(false);
  const [accepted, setAccepted] = useState(null);
  const settledRef = useRef(false);

  const bid = bookingId || offer?.booking_id;

  useEffect(() => {
    setOffer(initialOffer);
  }, [initialOffer]);

  // Closing the box without answering counts as No (only for cancel offers, not disruption cards).
  useEffect(() => {
    return () => {
      if (!settledRef.current && bid && !decisionId && offer?.status === "OFFERED") {
        post(`/api/bookings/${bid}/rebook-offer/decline`).catch(() => {});
      }
    };
  }, [bid, decisionId, offer?.status]);

  if (!offer) return null;

  const isHotel = offer.kind === "HOTEL" || offer.payment_type === "PAY_AFTER";

  const handleAccept = async () => {
    if (!bid || busy) return;
    setBusy(true);
    try {
      const res = await post(`/api/bookings/${bid}/rebook-offer/accept`, {});
      settledRef.current = true;
      setAccepted(res);
      const amtText =
        res.payment_type === "PAY_AFTER"
          ? "Pay at hotel (" + inr(res.amount) + ")"
          : inr(res.amount) + " (" + res.payment_status + ")";
      ui.toast("Rebooked: " + res.label + " \u00b7 " + amtText);
      if (onDone) onDone(res);
    } catch (e) {
      if (e.payload && e.payload.offer) {
        setOffer(e.payload.offer);
      }
      ui.toast(e.message);
    } finally {
      setBusy(false);
    }
  };

  const handleDecline = async () => {
    if (busy) return;
    setBusy(true);
    settledRef.current = true;
    try {
      if (decisionId) {
        await post(`/api/decisions/${decisionId}/decline`);
      } else if (bid) {
        await post(`/api/bookings/${bid}/rebook-offer/decline`);
      }
      if (onDone) onDone(null);
    } catch (e) {
      settledRef.current = false;
      ui.toast(e.message);
    } finally {
      setBusy(false);
    }
  };

  if (accepted) {
    return (
      <div className={compact ? "acard" : "plan"}>
        <b>Rebooked</b>
        <p>
          New booking: <b>{accepted.label}</b>
        </p>
        <p className="sub">
          {accepted.payment_type === "PAY_AFTER"
            ? "Amount: " + inr(accepted.amount) + " \u00b7 Payment: Pay at hotel"
            : "Amount charged: " + inr(accepted.amount) + " \u00b7 Payment status: " + accepted.payment_status}
        </p>
        {accepted.manual_old_note && <p className="sub">{accepted.manual_old_note}</p>}
      </div>
    );
  }

  return (
    <div className={compact ? "acard" : "plan"}>
      <b>Would you like to rebook?</b>
      {offer.available ? (
        <>
          <p>
            <i>
              {"Your best available rebooking option: "}
              <b>{offer.option_label}</b>
              {" at price "}
              <b>{inr(offer.price)}</b>
              {" on "}
              <b>{offer.date || "upcoming date"}</b>
            </i>
          </p>
          <p className="sub">
            {"Time: " + (offer.time || "TBD") + " \u00b7 " + (offer.source_label || "simulated estimate")}
          </p>
          {offer.price_changed && offer.previous_price != null && (
            <p className="sub">
              {"Price updated from earlier backup (" + inr(offer.previous_price) + ") to " + inr(offer.price) + "."}
            </p>
          )}
          {offer.over_limit && (
            <p className="sub" style={{ color: "#b45309" }}>
              {"Above your auto-rebook limit. Confirming Yes counts as explicit approval for " + inr(offer.price) + "."}
            </p>
          )}
          {isHotel ? (
            <p className="sub">Payment: Pay at hotel (pay at checkout).</p>
          ) : !offer.paypal_configured ? (
            <p className="sub">PayPal sandbox is not configured right now.</p>
          ) : offer.paypal_saved === false ? (
            <p className="sub">Connect PayPal in Profile &gt; Payments first to rebook.</p>
          ) : null}
          {offer.manual_old_booking && (
            <p className="sub">Note: Refund for your manually added booking is not handled by Waypoint.</p>
          )}
        </>
      ) : (
        <p className="sub">
          {offer.limit_reason || "No available rebooking option found right now."}
        </p>
      )}
      <small className="muted" style={{ display: "block", marginTop: 6 }}>
        Backup options are estimates only (no seat is held or price locked), and Waypoint does not predict disruptions.
      </small>
      <div className="cta" style={{ marginTop: 10 }}>
        {offer.available && (
          <button type="button" className="btn sm primary" disabled={busy} onClick={handleAccept}>
            {busy ? "Rebooking..." : "Yes, rebook"}
          </button>
        )}
        <button type="button" className="btn sm" disabled={busy} onClick={handleDecline}>
          {decisionId ? "No" : "No, keep it cancelled"}
        </button>
      </div>
    </div>
  );
}
