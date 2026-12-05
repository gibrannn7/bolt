import React, { useState } from "react";

interface TokenGateProps {
  errorMessage: string | null;
  submitting: boolean;
  onUnlock: (token: string, remember: boolean) => void;
}

export const TokenGate: React.FC<TokenGateProps> = ({
  errorMessage,
  submitting,
  onUnlock,
}) => {
  const [tokenInput, setTokenInput] = useState("");
  const [rememberDevice, setRememberDevice] = useState(true);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!tokenInput.trim() || submitting) return;
    onUnlock(tokenInput.trim(), rememberDevice);
  };

  return (
    <div className="min-h-screen bg-[#0A0C0F] text-[#E6EDF3] flex items-center justify-center p-4">
      <div className="w-full max-w-md bg-[#111419] border border-[#222832] rounded-[3px]">
        <div className="px-5 py-3.5 bg-[#161B22] border-b border-[#222832] flex items-center justify-between">
          <span className="font-mono text-xs font-semibold tracking-wider text-[#E6EDF3]">
            BOLT // v2.2 TELEMETRY
          </span>
          <span className="font-mono text-[10px] tracking-wider uppercase px-2 py-0.5 border border-[#30363D] bg-[#0A0C0F] text-[#848D97] rounded-[2px]">
            READ-ONLY
          </span>
        </div>
        <form onSubmit={handleSubmit} className="p-5 space-y-4">
          <div className="space-y-1">
            <p className="text-[11px] font-semibold uppercase tracking-wider text-[#848D97]">
              Operator Authentication Required
            </p>
            <p className="text-xs text-[#848D97] leading-relaxed">
              Enter your read-only <code className="font-mono text-[#E6EDF3]">DASHBOARD_ACCESS_TOKEN</code>.
              Click <code className="font-mono text-[#E6EDF3]">LOCK</code> in the header anytime to clear this browser&apos;s stored token.
            </p>
          </div>
          <div>
            <label
              htmlFor="bolt-token-input"
              className="block text-[10px] font-semibold uppercase tracking-wider text-[#848D97] mb-1.5"
            >
              Access Token
            </label>
            <input
              id="bolt-token-input"
              type="password"
              autoFocus
              autoComplete="off"
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder="Paste bearer token..."
              className="w-full px-3 py-2 bg-[#0A0C0F] border border-[#222832] focus:border-[#10B981] focus:outline-none rounded-[3px] font-mono text-xs text-[#E6EDF3] placeholder:text-[#484F58]"
            />
          </div>
          <label className="flex items-center gap-2 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={rememberDevice}
              onChange={(e) => setRememberDevice(e.target.checked)}
              className="h-3.5 w-3.5 accent-[#10B981] bg-[#0A0C0F] border border-[#30363D] rounded-[2px] cursor-pointer"
            />
            <span className="font-mono text-[11px] text-[#848D97]">
              Remember this device (localStorage; uncheck for tab-only sessionStorage)
            </span>
          </label>
          {errorMessage && (
            <div className="px-3 py-2 bg-[#EF4444]/10 border border-[#EF4444]/40 rounded-[3px] font-mono text-[11px] text-[#EF4444]">
              {errorMessage}
            </div>
          )}
          <button
            type="submit"
            disabled={submitting || !tokenInput.trim()}
            className="w-full py-2 px-4 bg-[#10B981] hover:bg-[#0EA572] disabled:bg-[#222832] disabled:text-[#484F58] text-[#0A0C0F] font-mono text-xs font-semibold uppercase tracking-wider rounded-[3px] transition-colors cursor-pointer disabled:cursor-not-allowed"
          >
            {submitting ? "VERIFYING..." : "UNLOCK TELEMETRY"}
          </button>
        </form>
      </div>
    </div>
  );
};
