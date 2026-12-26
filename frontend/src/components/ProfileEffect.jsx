import { useEffect, useRef, useState } from "react";
import { ProfileEffect as VltProfileEffect } from "vlt-ui";

/* Only keep the sandboxed effect iframe mounted while its host banner is
   near the viewport: scrolling down a creator's posts shouldn't leave an
   animated canvas/SVG/blur iframe running off-screen. */
export default function ProfileEffect(props) {
  const marker = useRef(null);
  const [inView, setInView] = useState(true);

  useEffect(() => {
    const host = marker.current?.parentElement;
    if (!host || typeof IntersectionObserver !== "function") return;
    const io = new IntersectionObserver(
      entries => setInView(entries.some(e => e.isIntersecting)),
      { rootMargin: "120px 0px" },
    );
    io.observe(host);
    return () => io.disconnect();
  }, []);

  return (
    <>
      <span ref={marker} hidden aria-hidden="true" />
      {inView && <VltProfileEffect {...props} />}
    </>
  );
}
