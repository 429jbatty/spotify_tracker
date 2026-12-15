import { ArrowUpRight } from "lucide-react";
import { Link } from "react-router-dom";

export default function ExploreLink({ to, children }) {
  return (
    <Link
      to={to}
      className="mt-4 inline-flex items-center gap-2 rounded-sm font-semibold text-primary underline-offset-4 hover:underline focus-visible:ring-2 sm:text-lg"
    >
      {children}
      <ArrowUpRight aria-hidden="true" className="size-5" />
    </Link>
  );
}
