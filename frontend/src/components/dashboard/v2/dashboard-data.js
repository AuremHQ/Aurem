/**
 * dashboard-data.js — Iter 212m-81 — JS port of `lib/dashboard-data.ts`
 * from the v0 design pack `sidebar-changes.zip`. Sample data only — the
 * real production wiring replaces these arrays with live API responses.
 */


export const diffLines = [
  { type: "ctx", text: "  import { NextResponse } from 'next/server'" },
  { type: "del", text: "- import { getSession } from './lib/auth'" },
  { type: "add", text: "+ import { getCachedSession } from './lib/auth'" },
  { type: "ctx", text: "" },
  { type: "add", text: "+ export const runtime = 'edge'" },
  { type: "ctx", text: "" },
  { type: "ctx", text: "  export async function middleware(req: Request) {" },
  { type: "del", text: "-   const session = await getSession(req)" },
  { type: "add", text: "+   const session = await getCachedSession(req)" },
  { type: "ctx", text: "    if (!session) return NextResponse.redirect('/login')" },
  { type: "ctx", text: "  }" },
];

export const shipFiles = [
  { path: "backend/auth_middleware.py", added: 47, removed: 12 },
  { path: "frontend/ChatPanel.jsx",     added: 8,  removed: 3  },
];

export const previewMeta = { url: "aurem.vercel.app", buildTime: "1.2s" };


