"""Format adapters for native labels kept separately from copper at import."""
def add_layout_labels(cell,layers):
    import gdstk
    from .resources import cancel_check

    for key,rows in layers.items():
        layer,texttype=map(int,key.split('/'))
        for text,x,y,rotation,magnification,anchor,reflection in rows:
            cancel_check()
            cell.add(gdstk.Label(text,(x,y),anchor=anchor,rotation=rotation,
                                 magnification=magnification,x_reflection=reflection,
                                 layer=layer,texttype=texttype))
