import type { ThreadRow } from '~/utils/thread';

/** A few tool-heavy turns can be more expensive than hundreds of plain messages. */
export function isHeavyHistory(rows: readonly Pick<ThreadRow, 'message'>[]): boolean {
  let chars = 0;
  let parts = 0;
  for (const { message } of rows) {
    if (message.historyStub) return true;
    chars += message.historyMetrics?.chars ?? message.text?.length ?? 0;
    const content = Array.isArray(message.content) ? message.content : [];
    parts += content.length;
    if (chars > 256 * 1024 || parts > 100) return true;
    // Tool output and reasoning need not appear in message.text. Inspect string
    // lengths without serializing large objects on the render path.
    for (const part of content) {
      // Streaming updates can temporarily leave holes at earlier step indices.
      if (part == null || typeof part !== 'object') continue;
      if ('tool_call' in part && part.tool_call && typeof part.tool_call === 'object') {
        const call = part.tool_call;
        if ('output' in call && typeof call.output === 'string') chars += call.output.length;
        if ('args' in call && typeof call.args === 'string') chars += call.args.length;
      }
      if ('think' in part && typeof part.think === 'string') chars += part.think.length;
      if (chars > 256 * 1024) return true;
    }
  }
  return false;
}

export function needsExpansion(message: ThreadRow['message']): boolean {
  return (
    message.historyStub === true &&
    'historyOversized' in message &&
    message.historyOversized === true
  );
}
