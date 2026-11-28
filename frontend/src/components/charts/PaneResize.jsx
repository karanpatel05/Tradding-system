import { useRef } from "react";

// Read the resolved tracks so the same handles work after responsive reflow.
export default function PaneResize({direction}) {
  const drag=useRef(null);
  const horizontal=direction==="width";
  const property=horizontal?"gridTemplateColumns":"gridTemplateRows";
  return <div className={"cx-resize cx-resize-"+direction} role="separator"
    aria-label={"Resize pane "+direction} aria-orientation={horizontal?"vertical":"horizontal"}
    title={"Drag to resize pane "+direction}
    onPointerDown={event=>{
      const pane=event.currentTarget.parentElement, grid=pane.parentElement;
      const style=getComputedStyle(grid);
      const tracks=style[property].split(" ").map(parseFloat);
      const columns=style.gridTemplateColumns.split(" ").length;
      const index=Array.from(grid.children).indexOf(pane);
      const track=horizontal?index%columns:Math.floor(index/columns);
      if(track===tracks.length-1) {
        const panel=grid.nextElementSibling;
        if(horizontal || !panel?.classList.contains("cx-bottom")) return;
        drag.current={panel,height:panel.getBoundingClientRect().height,start:event.clientY};
      } else {
        const pairSize=tracks[track]+tracks[track+1];
        const min=Math.min(pairSize/2,horizontal?120:parseFloat(style.getPropertyValue("--cx-row-min")));
        drag.current={grid,columns,tracks,track,min,start:horizontal?event.clientX:event.clientY};
      }
      event.currentTarget.setPointerCapture(event.pointerId);
    }}
    onPointerMove={event=>{
      if(!drag.current) return;
      const {panel,grid,columns,tracks,track,min,start}=drag.current;
      if(panel) {
        const total=panel.parentElement.clientHeight;
        if(total===0) return;
        const height=Math.min(total*.5,Math.max(40,drag.current.height+start-event.clientY));
        panel.style.setProperty("--cx-panel-height",height/total*100+"%");
        return;
      }
      const next=[...tracks];
      const delta=(horizontal?event.clientX:event.clientY)-start;
      const available=tracks[track+1]-min;
      const move=Math.max(min-tracks[track],Math.min(available,delta));
      next[track]+=move;
      next[track+1]-=move;
      // Keep proportions when the viewport changes. Each responsive column count
      // has its own tracks, so resizing a desktop layout cannot force columns on a phone.
      const floor=horizontal?"0":"var(--cx-row-min)";
      grid.style.setProperty("--cx-"+(horizontal?"cols":"rows")+"-"+columns,
        next.map(n=>"minmax("+floor+","+n+"fr)").join(" "));
    }}
    onLostPointerCapture={()=>{drag.current=null;}}/>;
}
