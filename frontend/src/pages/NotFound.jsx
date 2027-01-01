import React, { useEffect, useState } from "react";
import { Link, useLocation } from "react-router-dom";

export function RickshawGame() {
  const [lane, setLane] = useState(1);
  const [passenger, setPassenger] = useState(0);
  const [score, setScore] = useState(0);
  const [seconds, setSeconds] = useState(30);
  const [playing, setPlaying] = useState(false);
  useEffect(() => {
    if (!playing || seconds <= 0) return;
    const id = setInterval(() => setSeconds((s) => Math.max(0, s - 1)), 1000);
    return () => clearInterval(id);
  }, [playing, seconds]);
  useEffect(() => { if (seconds === 0) setPlaying(false); }, [seconds]);
  const move = (d) => setLane((l) => Math.min(2, Math.max(0, l + d)));
  const collect = () => {
    if (!playing) return;
    if (lane === passenger) {
      setScore((s) => s + 1);
      setPassenger((p) => (p + 1 + Math.floor(Math.random() * 2)) % 3);
    }
  };
  const start = () => { setScore(0); setSeconds(30); setLane(1); setPassenger(0); setPlaying(true); };
  return (
    <section aria-label="Rickshaw 404 game" data-testid="rickshaw-404-game" style={{ maxWidth: 560, margin: "24px auto", textAlign: "center" }}>
      <p data-testid="rickshaw-score">Passengers: {score} · Time: {seconds}s</p>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 8, minHeight: 150 }}>
        {[0, 1, 2].map((i) => (
          <div key={i} data-testid={`rickshaw-lane-${i}`} style={{ borderTop: "4px dashed currentColor", paddingTop: 12, opacity: lane === i ? 1 : 0.55 }}>
            <div aria-hidden="true" style={{ fontSize: 34 }}>{passenger === i ? "🧍" : "·"}</div>
            <div aria-hidden="true" style={{ fontSize: 44 }}>{lane === i ? "🛺" : ""}</div>
          </div>
        ))}
      </div>
      <div style={{ display: "flex", gap: 8, justifyContent: "center", flexWrap: "wrap" }}>
        <button type="button" onClick={() => move(-1)}>← Left</button>
        <button type="button" onClick={collect} disabled={!playing}>Pick up</button>
        <button type="button" onClick={() => move(1)}>Right →</button>
        <button type="button" onClick={start}>{playing ? "Restart" : "Start game"}</button>
      </div>
      <p>Move the rickshaw to the passenger lane, then pick them up. 30 seconds.</p>
      <p><Link to="/" data-testid="not-found-home-link">Back to home</Link></p>
    </section>
  );
}

export default function NotFound() {
  const location = useLocation();
  useEffect(() => {
    const prevTitle = document.title;
    document.title = "404 · Page not found — AUREM";
    const meta = document.querySelector('meta[name="robots"]');
    const prevContent = meta ? meta.getAttribute("content") : null;
    let injected = null;
    if (meta) meta.setAttribute("content", "noindex, follow");
    else { injected = document.createElement("meta"); injected.name = "robots"; injected.content = "noindex, follow"; document.head.appendChild(injected); }
    return () => { document.title = prevTitle; if (meta && prevContent !== null) meta.setAttribute("content", prevContent); if (injected && injected.parentNode) injected.parentNode.removeChild(injected); };
  }, []);
  return (
    <main data-testid="not-found-page" style={{ minHeight: "100vh", background: "var(--bg, #0b0b12)", color: "var(--text, #eaeaea)", padding: "48px 24px", fontFamily: "'JetBrains Mono', monospace", textAlign: "center" }}>
      <div style={{ fontSize: 72, fontWeight: 900, color: "var(--warning, #f5a524)" }}>404</div>
      <h1>Wrong turn. The rickshaw is here.</h1>
      <p>The URL <code data-testid="not-found-path">{location.pathname}</code> does not match any page on AUREM.</p>
      <RickshawGame />
      <p><Link to="/dashboard" data-testid="not-found-dashboard-link">Open dashboard</Link></p>
    </main>
  );
}
