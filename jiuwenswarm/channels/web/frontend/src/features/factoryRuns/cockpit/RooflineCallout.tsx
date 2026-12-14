import { useLayoutEffect, useRef, useState } from 'react';
import { DUAL_ROOFLINE_BOUNDS } from './cockpitModel';

interface Callout {
  x: number;
  y: number;
  label: string;
  markers: readonly unknown[];
}

const margin = 3;

export function RooflineCallout({ x, y, label, markers }: Callout) {
  const text = useRef<SVGTextElement>(null);
  const [offset, setOffset] = useState<{ x: number; y: number; endX: number; endY: number }>();

  useLayoutEffect(() => {
    const node = text.current;
    if (!node?.ownerSVGElement) return;

    const { plotLeft, plotRight, plotTop, plotBottom } = DUAL_ROOFLINE_BOUNDS;
    const labelBox = node.getBBox();
    const { width, height } = labelBox;
    const left = labelBox.x - node.x.baseVal.getItem(0).value;
    const top = labelBox.y - node.y.baseVal.getItem(0).value;
    const minX = plotLeft + margin;
    const maxX = plotRight - width - margin;
    const minY = plotTop + margin;
    const maxY = plotBottom - height - margin;
    const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(max, value));
    const obstacles = Array.from(
      node.ownerSVGElement.querySelectorAll<SVGGraphicsElement>('[data-roofline-marker], text'),
    ).filter((item) => item !== node && !item.hasAttribute('transform')).map((item) => item.getBBox());

    // Search from the anchor outward, including clamped edges even when the grid misses them.
    const candidates = [];
    for (let dy = -Math.ceil((plotBottom - plotTop) / 8); dy <= (plotBottom - plotTop) / 8; dy++) {
      for (let dx = -Math.ceil((plotRight - plotLeft) / 12); dx <= (plotRight - plotLeft) / 12; dx++) {
        const boxX = clamp(x - width / 2 + dx * 12, minX, maxX);
        const boxY = clamp(y - height / 2 + dy * 8, minY, maxY);
        const endX = clamp(x, boxX, boxX + width);
        const endY = clamp(y, boxY, boxY + height);
        const distance = Math.hypot(endX - x, endY - y);
        if (distance >= 10) candidates.push({ boxX, boxY, endX, endY, distance });
      }
    }
    const spot = maxX >= minX && maxY >= minY
      ? candidates.sort((a, b) => a.distance - b.distance).find(({ boxX, boxY }) =>
          obstacles.every((box) =>
            boxX + width + margin <= box.x || boxX >= box.x + box.width + margin ||
            boxY + height + margin <= box.y || boxY >= box.y + box.height + margin,
          ),
        )
      : undefined;
    setOffset(spot ? { x: spot.boxX - left, y: spot.boxY - top, endX: spot.endX, endY: spot.endY } : undefined);
  }, [x, y, label, markers]);

  return (
    <g pointerEvents="none" visibility={offset ? 'visible' : 'hidden'}>
      {offset && <line x1={x} y1={y} x2={offset.endX} y2={offset.endY} stroke="#475569" strokeWidth="1" />}
      <text
        ref={text}
        x={offset?.x ?? 0}
        y={offset?.y ?? 0}
        fill="#0f172a"
        stroke="#ffffff"
        strokeWidth="2"
        paintOrder="stroke"
        fontSize="10"
        fontWeight="800"
        fontFamily="SF Mono,Menlo,monospace"
        data-testid="factory-runs-roofline-callout"
      >
        {label}
      </text>
    </g>
  );
}
