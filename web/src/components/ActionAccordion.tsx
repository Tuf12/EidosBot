import React, { useState } from 'react';
import { ChevronDown, ChevronRight, Terminal, Copy, Check, Loader2 } from 'lucide-react';
import { ChatAction } from '../types/gateway';
import { copyToClipboard } from './MarkdownRenderer';

interface ActionAccordionProps {
  actions: ChatAction[];
  isStreaming?: boolean;
}

export const ActionAccordion: React.FC<ActionAccordionProps> = ({
  actions,
  isStreaming = false,
}) => {
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);

  if (!actions || actions.length === 0) return null;

  const pendingAction = actions.find((a) => a.pending);
  const latestAction = actions[actions.length - 1];

  const handleCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    const formatted = actions
      .map(
        (a, i) =>
          `[Step ${i + 1}] ${a.tool}\nArguments:\n${a.arguments || '(none)'}\nResult:\n${a.result || (a.pending ? '(running)' : '(empty)')}`
      )
      .join('\n\n---\n\n');
    await copyToClipboard(formatted);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="my-2 rounded-xl border border-[#44475a]/70 bg-[#1e1f29]/90 overflow-hidden text-xs shadow-sm">
      <button
        type="button"
        onClick={() => setExpanded(!expanded)}
        className="w-full flex items-center justify-between px-3 py-2 text-[#6272a4] hover:text-[#8be9fd] hover:bg-[#282a36]/50 transition text-left select-none"
      >
        <div className="flex items-center gap-2 min-w-0">
          <Terminal className="w-3.5 h-3.5 text-[#8be9fd] shrink-0" />
          <span className="font-semibold text-[11px] uppercase tracking-wider text-[#8be9fd] shrink-0">
            Actions ({actions.length})
          </span>
          {pendingAction ? (
            <span className="inline-flex items-center gap-1.5 text-[11px] text-[#50fa7b] font-medium truncate">
              <Loader2 className="w-3 h-3 animate-spin shrink-0 text-[#50fa7b]" />
              <span className="truncate">Running {pendingAction.tool}…</span>
            </span>
          ) : latestAction ? (
            <span className="text-[11px] text-[#6272a4] truncate hidden sm:inline">
              · {latestAction.tool}
            </span>
          ) : null}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <span
            onClick={handleCopy}
            title="Copy actions and tool outputs"
            className="p-1 hover:text-[#f8f8f2] transition cursor-pointer"
          >
            {copied ? <Check className="w-3 h-3 text-[#50fa7b]" /> : <Copy className="w-3 h-3" />}
          </span>
          {expanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
        </div>
      </button>

      {expanded && (
        <div className="p-2.5 border-t border-[#44475a]/50 bg-[#14151b] space-y-2 max-h-80 overflow-y-auto">
          {actions.map((action, index) => (
            <div
              key={`${action.tool}-${index}`}
              className="rounded-lg border border-[#44475a]/70 bg-[#1e1f29] px-2.5 py-2 text-[11px]"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-semibold text-[#8be9fd]">{action.tool}</span>
                {action.pending ? (
                  <span className="inline-flex items-center gap-1 text-[10px] text-[#50fa7b] font-medium">
                    <Loader2 className="w-3 h-3 animate-spin" />
                    Running…
                  </span>
                ) : (
                  <span className="text-[10px] text-[#6272a4]">Step {index + 1}</span>
                )}
              </div>
              {action.arguments ? (
                <div className="mt-1 font-mono text-[11px] text-[#6272a4] bg-[#14151b]/80 rounded p-1.5 break-words whitespace-pre-wrap select-text">
                  {action.arguments}
                </div>
              ) : null}
              {action.result ? (
                <div className="mt-1.5 font-mono text-[11px] text-[#f8f8f2]/90 bg-[#14151b] rounded p-1.5 break-words whitespace-pre-wrap select-text max-h-40 overflow-y-auto">
                  {action.result}
                </div>
              ) : null}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};
