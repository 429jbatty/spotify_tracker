import { useMemo } from "react";
import {
  BarElement,
  CategoryScale,
  Chart as ChartJS,
  LinearScale,
  Tooltip,
} from "chart.js";
import { Bar } from "react-chartjs-2";
import { getChartColor } from "./chartTheme";

ChartJS.register(BarElement, CategoryScale, LinearScale, Tooltip);

function LegendItem({ color, label }) {
  return (
    <span className="flex items-center gap-2 text-xs text-muted-foreground">
      <span className="size-3 rounded-sm" style={{ backgroundColor: color }} />
      {label}
    </span>
  );
}

export default function NewToYouTrend({ series, compact = false }) {
  const newColor = getChartColor(compact ? "--chart-4" : "--chart-3");
  const catalogColor = compact ? "#ffce91" : getChartColor("--chart-1");
  const data = useMemo(
    () => ({
      labels: series.map((point) => point.label),
      datasets: [
        {
          backgroundColor: newColor,
          borderSkipped: false,
          data: series.map((point) => point.newToYou),
          label: "New-to-you listening",
        },
        {
          backgroundColor: catalogColor,
          borderRadius: compact ? { topLeft: 3, topRight: 3 } : 0,
          borderSkipped: false,
          data: series.map((point) => point.catalog),
          label: "Catalog listening",
        },
      ],
    }),
    [series, newColor, catalogColor, compact]
  );

  const options = useMemo(
    () => ({
      responsive: true,
      ...(compact && { animation: false }),
      maintainAspectRatio: false,
      interaction: { intersect: false, mode: "index" },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            footer: (items) => {
              const point = series[items[0]?.dataIndex];
              return point?.rangeLabel ?? "";
            },
            label: (context) =>
              `${context.dataset.label}: ${context.parsed.y.toLocaleString()}`,
          },
        },
      },
      scales: {
        x: {
          stacked: true,
          border: { display: false },
          grid: { display: false },
          ticks: {
            autoSkip: !compact,
            color: getChartColor("--muted-foreground"),
            font: { size: compact ? 12 : 10 },
            maxRotation: 0,
            ...(compact ? {
              callback(value) {
                const month = this.getLabelForValue(value);
                return this.chart.width < 390 ? month[0] : month;
              },
            } : { maxTicksLimit: 8 }),
          },
        },
        y: {
          beginAtZero: true,
          stacked: true,
          border: { display: false },
          grid: { color: "rgba(115, 115, 115, 0.14)" },
          ticks: {
            color: getChartColor("--muted-foreground"),
            precision: 0,
            ...(compact && { display: false, maxTicksLimit: 5 }),
          },
        },
      },
    }),
    [series, compact]
  );

  const legend = (
    <div className={compact ? "flex justify-center gap-6" : "flex flex-wrap gap-4"}>
      <LegendItem color={newColor} label="New to you" />
      <LegendItem color={catalogColor} label="Catalog" />
    </div>
  );
  const chart = (
    <Bar
      aria-label="New-to-you listening compared with catalog listening over time"
      aria-description={compact ? series.map(({ label, newToYou, catalog }) =>
        `${label} — ${newToYou} new to you, ${catalog} catalog`
      ).join(". ") : undefined}
      data={data}
      options={options}
      role="img"
    />
  );

  if (compact) {
    return (
      <div className="grid min-w-0 gap-2">
        <div className="relative h-32 min-w-0 sm:h-40">{chart}</div>
        {legend}
      </div>
    );
  }

  const hasActivity = series.some((point) => point.total > 0);
  return (
    <section className="rounded-lg border border-border/80 bg-background p-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h2 className="text-xl font-semibold tracking-tight text-foreground">
            New-to-you listening trend
          </h2>
          <p className="mt-1 text-sm text-muted-foreground">
            How much of each period was spent with new discoveries versus your catalog.
          </p>
        </div>
        {legend}
      </div>

      {hasActivity ? (
        <div className="mt-4 h-60">{chart}</div>
      ) : (
        <div className="mt-4 flex h-60 items-center justify-center text-sm text-muted-foreground">
          New-to-you listening trends will appear after dated listens are available.
        </div>
      )}
    </section>
  );
}
