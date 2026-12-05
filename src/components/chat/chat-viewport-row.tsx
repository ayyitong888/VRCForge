import { useLayoutEffect, useRef, useState, type ReactNode, type ComponentPropsWithoutRef } from "react";

/** Keep the measured slot for scroll anchoring, but unmount its expensive content outside the viewport buffer. */
export function ChatViewportRow({ children, style, placeholder, forceMount, ...props }: ComponentPropsWithoutRef<"div"> & { placeholder?: ReactNode; forceMount?: boolean }) {
  const slot = useRef<HTMLDivElement>(null);
  const measured = useRef(96);
  const [visible, setVisible] = useState(false);
  useLayoutEffect(() => {
    const node = slot.current;
    const root = node?.closest<HTMLElement>("[data-chat-history-scroll]");
    if (!node || !root) return;
    const bounds = root.getBoundingClientRect();
    const item = node.getBoundingClientRect();
    setVisible(item.bottom >= bounds.top - 400 && item.top <= bounds.bottom + 400);
    const view = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting), {
      root, rootMargin: "400px 0px",
    });
    view.observe(node);
    return () => view.disconnect();
  }, []);
  useLayoutEffect(() => {
    if (!visible || !slot.current) return;
    const node = slot.current;
    const measure = () => { measured.current = node.getBoundingClientRect().height; };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [visible]);
  const mounted = visible || forceMount;
  return <div ref={slot} {...props} style={mounted ? style : { ...style, height: measured.current }}
    data-chat-viewport-mounted={mounted || undefined}>{mounted ? children : placeholder}</div>;
}
