import React, { useState } from 'react';
import { ChevronDown, ChevronRight, Brain, Copy, Check, Volume2, Square, Loader2 } from 'lucide-react';
import { copyToClipboard } from './MarkdownRenderer';

interface ThoughtAccordionProps {
  thoughts: string[];
  playbackId?: string;
  isPlaying?: boolean;
  isBuffering?: boolean;
  onPlayAudio?: (text: string, messageId: string) => void;
  onStopAudio?: () => void;
  isStreaming?: boolean;
}

export const ThoughtAccordion: React.FC<ThoughtAccordionProps> = ({
  thoughts,
  playbackId,
  isPlaying = false,
  isBuffering = false,
  onPlayAudio,
  onStopAudio,
  isStreaming = false,
}) => {
  // Reasoning stream defaults to OPEN so user sees it live in real time
  const [expanded, setExpanded] = useState(true);
  const [copied, setCopied] = useState(false);

  if (!thoughts || thoughts.length === 0) return null;

  const fullThoughtText = thoughts.join('\n\n');

  const handleCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    await copyToClipboard(fullThoughtText);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const handleSpeak = (e: React.MouseEvent) => {
    e.stopPropagation();
    e.preventDefault();
    if (!onPlayAudio || !playbackId) return;
    if (isPlaying) {
      onStopAudio?.();
      return;
    }
    onPlayAudio(fullThoughtText, playbackId);
  };

  return (
    <div
      className={`my-2 rounded-xl border bg-[#1e1f29]/80 overflow-hidden text-xs shadow-sm transition-colors ${
        isStreaming
          ? 'border-[#bd93f9]/50 shadow-[#bd93f9]/5'
          : 'border-[#44475a]/70'
      }`}
    >
      <div className="w-full flex items-center justify-between px-3 py-2 bg-[#21222c]/80 select-none border-b border-[#44475a]/30">
        <div
          onClick={() => setExpanded(!expanded)}
          className="flex items-center gap-2 cursor-pointer flex-1 min-w-0 hover:text-[#bd93f9] transition"
        >
          <Brain className={`w-3.5 h-3.5 text-[#bd93f9] shrink-0 ${isStreaming ? 'animate-pulse' : ''}`} />
          <span className="font-semibold text-[11px] uppercase tracking-wider text-[#bd93f9] shrink-0">
            Reasoning Stream
          </span>
          <span className="text-[10px] text-[#6272a4] font-medium">
            ({thoughts.length} step{thoughts.length > 1 ? 's' : ''})
          </span>
          {isStreaming && (
            <span className="inline-flex items-center gap-1 text-[10px] text-[#bd93f9] font-medium animate-pulse ml-1">
              · Live Thinking…
            </span>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {onPlayAudio && playbackId && (
            <button
              type="button"
              onClick={handleSpeak}
              title={
                isBuffering
                  ? 'Synthesizing Kokoro speech...'
                  : isPlaying
                  ? 'Stop speech playback'
                  : 'Read reasoning aloud on this device (Kokoro TTS)'
              }
              className={`p-1 rounded hover:bg-[#44475a]/30 transition ${
                isPlaying
                  ? 'text-[#ff5555]'
                  : isBuffering
                  ? 'text-[#bd93f9]'
                  : 'text-[#6272a4] hover:text-[#bd93f9]'
              }`}
            >
              {isBuffering ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : isPlaying ? (
                <Square className="w-3.5 h-3.5 fill-current" />
              ) : (
                <Volume2 className="w-3.5 h-3.5" />
              )}
            </button>
          )}

          <button
            type="button"
            onClick={handleCopy}
            title="Copy reasoning"
            className="p-1 rounded text-[#6272a4] hover:text-[#f8f8f2] hover:bg-[#44475a]/30 transition"
          >
            {copied ? <Check className="w-3.5 h-3.5 text-[#50fa7b]" /> : <Copy className="w-3.5 h-3.5" />}
          </button>

          <button
            type="button"
            onClick={() => setExpanded(!expanded)}
            title={expanded ? 'Collapse reasoning stream' : 'Expand reasoning stream'}
            className="p-1 rounded text-[#6272a4] hover:text-[#bd93f9] hover:bg-[#44475a]/30 transition"
          >
            {expanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
          </button>
        </div>
      </div>

      {expanded && (
        <div className="p-3 bg-[#14151b] font-mono text-[11px] leading-relaxed text-[#f8f8f2]/85 max-h-96 overflow-y-auto whitespace-pre-wrap select-text">
          {fullThoughtText}
          {isStreaming && (
            <span className="inline-block w-1.5 h-3.5 bg-[#bd93f9] animate-pulse ml-1 align-middle" />
          )}
        </div>
      )}
    </div>
  );
};
