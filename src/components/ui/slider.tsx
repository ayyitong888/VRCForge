import { forwardRef, type InputHTMLAttributes } from "react";
import { cn } from "../../lib/utils";

export type SliderProps = Omit<InputHTMLAttributes<HTMLInputElement>, "type">;

/** A native range control with themed focus and accent styling. */
export const Slider = forwardRef<HTMLInputElement, SliderProps>(function Slider({ className, ...props }, ref) {
  return (
    <input
      {...props}
      ref={ref}
      type="range"
      className={cn(
        "h-2 w-full min-w-0 cursor-pointer accent-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background disabled:pointer-events-none disabled:opacity-50",
        className,
      )}
    />
  );
});

Slider.displayName = "Slider";
