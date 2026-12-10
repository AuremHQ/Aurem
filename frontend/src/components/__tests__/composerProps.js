// Minimal props for rendering ChatComposer in tests (shared helper, no tests here).
const noop = () => {};
export const baseProps = () => ({
  GH_DOT_COLOR: { green: "#22c55e", amber: "#f59e0b", red: "#ef4444" },
  activeProject: { project_id: "p1", name: "Aurem" },
  agent: "ora", agents: [], attachments: [], busy: false, chatMode: "casual",
  dragOver: false, execMode: "prompt", exhausted: false,
  fileInputRef: { current: null }, ghDisplay: { title: "AuremHQ/Aurem", label: "AuremHQ/Aurem", color: "green" },
  handleExecModeChange: noop, handleFiles: noop, handleVisualBugAnalyze: noop,
  imageFilesRef: { current: [] }, input: "", lastIntentTier: null,
  matchSlashCommandsForUser: () => [], messages: [{ role: "assistant", content: "hi" }],
  onKeyDown: noop, openFilePicker: noop, opsHistoryOpen: false,
  rateLimitInfo: null, runSlashCommand: noop, scopeChipDismissed: false,
  send: (e) => e && e.preventDefault && e.preventDefault(), sessionId: "s1",
  setAgent: noop, setAttachments: noop, setChatMode: noop, setDetectedMode: noop,
  setDragOver: noop, setInput: noop, setOpsHistoryOpen: noop,
  setRateLimitInfo: noop, setScopeChipDismissed: noop, setShowRepoHelp: noop,
  setSlashIdx: noop, setSlashOpen: noop, setVisualBugAnalysis: noop,
  setWorkbenchReportId: noop, slashIdx: 0, slashOpen: false, stop: noop,
  stopArmed: false, taRef: { current: null }, visualBugAnalysis: null,
  workbenchReportId: null,
});
