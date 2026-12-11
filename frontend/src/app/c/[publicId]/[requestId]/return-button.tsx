import { Button } from "@/components/ui/button";

/** Phones may refuse to open an app without a tap, so there's always a button. */
export function ReturnButton({ url }: { url: string }) {
  return (
    <Button size="lg" className="h-11 w-full" render={<a href={url} />} nativeButton={false}>
      Back to the app
    </Button>
  );
}
