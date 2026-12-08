import { useEffect, useRef } from "react";
import type { TranscriptEntry } from "../TranscriptPanel";
import styles from "./LiveCaption.module.css";

export interface LiveCaptionProps {
  readonly entries: readonly TranscriptEntry[];
  readonly pendingUserText?: string;
}

/**
 * Conversational subtitle stream directly below the Voice Orb.
 * User utterances align right in subtle coral; Marcus replies align left on
 * warm surface cards; interim ASR text pulses softly until finalized.
 */
export function LiveCaption({ entries, pendingUserText }: LiveCaptionProps) {
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const pending = pendingUserText?.trim() ?? "";

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [entries.length, pending]);

  return (
    <section className={styles.panel} aria-label="对话字幕">
      {entries.length === 0 && !pending ? (
        <div className={styles.empty}>
          <p className={styles.emptyTitle}>你好，我是马库斯</p>
          <p className={styles.emptyHint}>开口说话后，这里会实时显示我们的对话</p>
        </div>
      ) : (
        <div className={styles.list}>
          {entries.map((entry) => {
            const isUser = entry.speaker === "user";
            return (
              <div
                key={entry.id}
                className={isUser ? styles.userRow : styles.agentRow}
              >
                <div className={isUser ? styles.userBubble : styles.agentBubble}>
                  <span className={styles.speaker}>{isUser ? "我" : "马库斯"}</span>
                  <p className={styles.text}>{entry.text}</p>
                </div>
              </div>
            );
          })}
          {pending ? (
            <div className={styles.userRow}>
              <div className={`${styles.userBubble} ${styles.pending}`}>
                <span className={styles.speaker}>我 · 识别中</span>
                <p className={styles.text}>{pending}</p>
              </div>
            </div>
          ) : null}
          <div ref={bottomRef} />
        </div>
      )}
    </section>
  );
}
