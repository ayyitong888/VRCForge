import { createContext, useContext, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { cn } from "../../../lib/utils";
import type { ChatImageSource } from "./chat-image-preview";
import { evictChatResourceImageCache, loadChatResourceImage, peekChatResourceImageCache, type ChatResourceImageScope } from "./load-chat-resource-image";

export const ChatResourceImageContext = createContext<ChatResourceImageScope | null>(null);
export const ReviewImageDisplayContext = createContext<((uri: string, displayed: boolean) => void) | null>(null);

export function isChatResourceImageUri(value: string): boolean {
  const sceneCapture = /^vrcforge:\/\/scene-capture-preview\/[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\?context=runtime%3A(?:[A-Za-z0-9._~+-]|%[0-9a-f]{2})+(?:&projectStore=[0-9a-f]{32})?&revision=[1-9][0-9]*&store=[0-9a-f]{32}$/i;
  const runtimeObservation = /^vrcforge:\/\/runtime-observation\/[0-9a-f]{32}\/frames\/[0-9]+\?context=runtime%3A(?:[A-Za-z0-9._~+-]|%[0-9a-f]{2})+(?:&projectStore=[0-9a-f]{32})?&revision=[1-9][0-9]*&store=[0-9a-f]{32}$/i;
  return sceneCapture.test(value) || runtimeObservation.test(value);
}

export function ChatCaptureThumbnail({ uri, alt, className, onOpen }: { uri: string; alt: string; className: string; onOpen: (image: ChatImageSource) => void }) {
  const context = useContext(ChatResourceImageContext);
  const { t } = useTranslation();
  if (!context || !isChatResourceImageUri(uri)) return <CaptureThumbnailPlaceholder className={className} label={t("chat.imageUnavailable")} />;
  return <AuthenticatedChatResourceImage uri={uri} alt={alt} context={context} className="h-full w-full object-contain" thumbnail={{ className, onOpen }} />;
}

function CaptureThumbnailPlaceholder({ className, label, onRetry }: { className: string; label: string; onRetry?: () => void }) {
  if (onRetry) {
    return (
      <button
        type="button"
        onClick={onRetry}
        data-chat-image-retry
        className={cn("flex w-full cursor-pointer items-center justify-center rounded-md border border-border bg-muted/40 px-2 text-center text-xs text-muted-foreground transition-colors hover:bg-muted/70 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring", className)}
      >
        <span role="status">{label}</span>
      </button>
    );
  }
  return <span role="status" className={cn("flex w-full items-center justify-center rounded-md border border-border bg-muted/40 px-2 text-center text-xs text-muted-foreground", className)}>
    {label}
  </span>;
}

export function AuthenticatedChatResourceImage({
  uri, alt, context, className, tooltip, thumbnail,
}: {
  uri: string;
  alt: string;
  context: ChatResourceImageScope;
  className?: string;
  tooltip?: string;
  thumbnail?: { className: string; onOpen: (image: ChatImageSource) => void };
}) {
  const [retryCount, setRetryCount] = useState(0);
  const reportDisplay = useContext(ReviewImageDisplayContext);
  const initialCached = peekChatResourceImageCache(context, uri) || "";
  const [src, setSrc] = useState(initialCached);
  const [status, setStatus] = useState<"loading" | "loaded" | "unavailable">(initialCached ? "loaded" : "loading");
  const slotRef = useRef<HTMLSpanElement | null>(null);
  const [visible, setVisible] = useState(() => Boolean(initialCached) || !thumbnail || typeof IntersectionObserver === "undefined");
  const { t } = useTranslation();
  useEffect(() => {
    if (!thumbnail || visible) return;
    const el = slotRef.current;
    if (!el) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        setVisible(true);
        observer.disconnect();
      }
    }, { rootMargin: "200px" });
    observer.observe(el);
    return () => observer.disconnect();
  }, [thumbnail, visible]);
  useEffect(() => {
    if (!visible) return;
    const cached = peekChatResourceImageCache(context, uri);
    if (cached) {
      setSrc(cached);
      setStatus("loaded");
      return;
    }
    const controller = new AbortController();
    setSrc("");
    setStatus("loading");
    void loadChatResourceImage(context, uri, controller.signal)
      .then((dataUrl) => {
        if (!controller.signal.aborted) setSrc(dataUrl);
      })
      .catch(() => {
        if (!controller.signal.aborted) setStatus("unavailable");
      });
    return () => controller.abort();
  }, [context.endpoint, context.chatId, context.projectPath, context.sessionId, context.clientTurnId, uri, visible, retryCount]);
  const unavailable = status === "unavailable";
  const handleRetry = () => {
    evictChatResourceImageCache(context, uri);
    setVisible(true);
    setRetryCount((count) => count + 1);
  };
  if (!src || unavailable) {
    if (thumbnail) {
      return (
        <span ref={slotRef} className={cn("block", thumbnail.className)}>
          <CaptureThumbnailPlaceholder
            className="h-full w-full"
            label={t(unavailable ? "chat.imageUnavailable" : "common.loading")}
            onRetry={unavailable ? handleRetry : undefined}
          />
        </span>
      );
    }
    if (unavailable) {
      return (
        <button type="button" onClick={handleRetry} data-chat-image-retry className="inline cursor-pointer underline-offset-2 hover:underline">
          <span role="status">{alt ? `${alt} · ${t("chat.imageUnavailable")}` : t("chat.imageUnavailable")}</span>
        </button>
      );
    }
    return alt ? <span>{alt}</span> : null;
  }
  // Inline images have no reserved box. Reveal them at their intrinsic size
  // in one DOM update, so the transcript can follow the new last line.
  const image = <img className={className} src={src} alt={alt} data-app-tooltip={tooltip}
    style={thumbnail || status === "loaded" ? undefined : { display: "none" }}
    onLoad={event => {
      if (thumbnail) reportDisplay?.(uri, event.currentTarget.naturalWidth > 0);
      else setStatus("loaded");
    }}
    onError={() => {
      if (thumbnail) reportDisplay?.(uri, false);
      evictChatResourceImageCache(context, uri);
      setStatus("unavailable");
    }} />;
  return thumbnail ? (
    <button
      type="button"
      className={cn("block w-full cursor-zoom-in overflow-hidden rounded-md border border-border bg-muted/40", thumbnail.className)}
      aria-haspopup="dialog"
      aria-label={alt ? `${t("chat.imagePreview")} · ${alt}` : t("chat.imagePreview")}
      onClick={() => thumbnail.onOpen({ src, alt })}
    >
      {image}
    </button>
  ) : image;
}
