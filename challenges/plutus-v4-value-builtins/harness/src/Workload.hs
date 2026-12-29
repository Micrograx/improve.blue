{-# LANGUAGE BangPatterns #-}
{-# LANGUAGE DeriveTraversable #-}
{-# LANGUAGE LambdaCase #-}
{-# LANGUAGE OverloadedStrings #-}

-- | Deterministic line-based workload loader and operation model for
-- PlutusCore.Value and PlutusCore.Arrays builtins.
--
-- What it loads is plain data: a Value is a map of its entries ('Entries').
-- This module imports neither PlutusCore.Value nor PlutusCore.Arrays, so no code
-- of a candidate has touched anything that is loaded.
--
-- Wire format (UTF-8 lines, '#' comments and blank lines ignored):
--   DEFVAL     <id> <entries>                    entries = 'NONE' or ';' separated c:t=q (c,t hex or '_' for empty bytes),
--                                                each c:t once and no q = 0
--   DEFVAL_GEN <id> <nPols> <toksPerPol> <negM>  synthesizes canonical multi-asset Value for scaling probes
--   DEFDATA    <id> <tokens...>                  prefix tree: I <int> | B <hex|_> | M <n> k v ... | L <n> ... | C <tag> <n> ...
--   DEFARR     <id> <items>                      'NONE' or ',' separated hex ByteStrings ('_' = empty bytes)
--   OP         <builtin> <args...>               builtin operations referencing defined ids
--                                                ('multiIndexArrayScattered' builds a GHC.Compact
--                                                scattered index list matching Benchmarks/Arrays.hs)
module Workload
  ( Op (..)
  , Entries
  , opName
  , loadWorkload
  ) where

import Control.DeepSeq (force, rnf)
import Control.Exception (evaluate)
import Control.Monad (replicateM_)
import Data.Bits (bit, shiftR, (.&.))
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Char8 as BC
import Data.IntMap.Strict (IntMap)
import qualified Data.IntMap.Strict as IntMap
import Data.Map.Strict (Map)
import qualified Data.Map.Strict as Map
import Data.Vector.Strict (Vector)
import qualified Data.Vector.Strict as Vector
import Data.Word (Word64, Word8)
import GHC.Compact (compact, compactAdd, getCompact)

import PlutusCore.Data (Data (..))

-- | What a Value holds, as plain data: for each currency its tokens and their
-- amounts. No currency is without tokens, and no amount is zero.
type Entries = Map ByteString (Map ByteString Integer)

-- | An operation on Values given as @v@: 'Entries' in the workload, and
-- PlutusCore.Value's own type once they have been made from those.
data Op v
  = OpInsertCoin !v !ByteString !ByteString !Integer
  | OpUnionValue !v !v
  | OpUnValueData !Data
  | OpScaleValue !Integer !v
  | OpKeepPolicies ![ByteString] !v
  | OpDropPolicies ![ByteString] !v
  | OpPolicies !v
  | OpAssetCount !v
  | OpLookupCoin !ByteString !ByteString !v
  | OpValueContains !v !v
  | OpValueData !v
  | OpMultiIndexArray !(Vector ByteString) ![Integer]
  | OpAccessors !v
  | OpChainNegFilter !v !ByteString !ByteString !Integer !ByteString
  deriving (Functor, Foldable, Traversable)

opName :: Op v -> String
opName = \case
  OpInsertCoin {} -> "insertCoin"
  OpUnionValue {} -> "unionValue"
  OpUnValueData {} -> "unValueData"
  OpScaleValue {} -> "scaleValue"
  OpKeepPolicies {} -> "keepPolicies"
  OpDropPolicies {} -> "dropPolicies"
  OpPolicies {} -> "policies"
  OpAssetCount {} -> "assetCount"
  OpLookupCoin {} -> "lookupCoin"
  OpValueContains {} -> "valueContains"
  OpValueData {} -> "valueData"
  OpMultiIndexArray {} -> "multiIndexArray"
  OpAccessors {} -> "accessors"
  OpChainNegFilter {} -> "chainNegFilter"

-- | The entries of a Value with exact totalSize = n (for the 40,000/40,001 boundary).
sizedEntries :: Int -> Entries
sizedEntries n = nested [(mkKey4 0x70 (i `div` 250), mkKey4 0x74 (i `mod` 250), 1) | i <- [0 .. n - 1]]

gridEntries :: Int -> Int -> Int -> Entries
gridEntries nPols toksPerPol negMod =
  nested
    [ (mkKey4 0x67 (i `div` toksPerPol), mkKey4 0x6b (i `mod` toksPerPol), amount)
    | i <- [0 .. nPols * toksPerPol - 1]
    , let amount = if negMod > 0 && i `mod` negMod == 0 then -(toInteger i + 1) else toInteger i + 1
    ]

nested :: [(ByteString, ByteString, Integer)] -> Entries
nested triples = Map.fromListWith (flip Map.union) [(c, Map.singleton t q) | (c, t, q) <- triples]

mkKey4 :: Word8 -> Int -> ByteString
mkKey4 tag i =
  BS.pack
    [ tag
    , fromIntegral ((i `shiftR` 16) .&. 0xff)
    , fromIntegral ((i `shiftR` 8) .&. 0xff)
    , fromIntegral (i .&. 0xff)
    ]

-- | Internal parsed operation before IO materialization of scattered compact lists.
data ParsedOp
  = PlainOp !(Op Entries)
  | ScatteredArrayOp !(Vector ByteString) ![Integer]

loadWorkload :: FilePath -> IO [Op Entries]
loadWorkload path = do
  raw <- BS.readFile path
  case parseLines (BC.lines raw) IntMap.empty IntMap.empty IntMap.empty [] of
    Left err -> fail ("workload parse error: " <> err)
    Right parsed -> do
      ops <- mapM materializeOp parsed
      mapM_ (evaluate . forceOp) ops
      pure ops

materializeOp :: ParsedOp -> IO (Op Entries)
materializeOp (PlainOp op) = pure op
materializeOp (ScatteredArrayOp arr idxs) = do
  let seed0 = fromIntegral (length idxs * 131 + Vector.length arr * 17) :: Word64
  scattered <- mkScatteredList (deterministicGapWidths seed0) idxs
  pure (OpMultiIndexArray arr scattered)

-- | Mirror upstream Benchmarks/Arrays.hs Note [Scattered index lists]:
-- interleave index cons cells with variable-stride 256-byte spacer Integers inside
-- a GHC.Compact region so major GC preserves the layout and hardware prefetchers
-- cannot lock onto a constant stride.
mkScatteredList :: [Int] -> [Integer] -> IO [Integer]
mkScatteredList gapWidths values = do
  region <- compact ()
  let go _ acc [] = pure acc
      go (width : widths) acc (v : vs) = do
        replicateM_ width (compactAdd region spacer)
        acc' <- getCompact <$> compactAdd region (v : acc)
        go widths acc' vs
      go [] acc _ = pure acc
  go gapWidths [] (reverse values)
  where
    spacer = bit 2048 :: Integer

-- | Deterministic variable gap widths in [2..30] (mean 16 -> ~4 KiB/gap), no RNG package needed.
deterministicGapWidths :: Word64 -> [Int]
deterministicGapWidths = go
  where
    go !s =
      let !s' = s * 6364136223846793005 + 1442695040888963407
          !w = 2 + fromIntegral ((s' `shiftR` 33) `mod` 29)
       in w : go s'

forceOp :: Op Entries -> ()
forceOp op = foldr (seq . rnf) () op `seq` case op of
  OpInsertCoin _ c t q -> rnf (c, t, q)
  OpUnionValue _ _ -> ()
  OpUnValueData d -> rnf d
  OpScaleValue c _ -> rnf c
  OpKeepPolicies ps _ -> rnf ps
  OpDropPolicies ps _ -> rnf ps
  OpPolicies _ -> ()
  OpAssetCount _ -> ()
  OpLookupCoin c t _ -> rnf (c, t)
  OpValueContains _ _ -> ()
  OpValueData _ -> ()
  OpMultiIndexArray arr is -> Vector.length arr `seq` rnf is
  OpAccessors _ -> ()
  OpChainNegFilter _ c t q p -> rnf (c, t, q, p)

parseLines
  :: [ByteString]
  -> IntMap Entries
  -> IntMap Data
  -> IntMap (Vector ByteString)
  -> [ParsedOp]
  -> Either String [ParsedOp]
parseLines [] _ _ _ acc = Right (reverse acc)
parseLines (ln : rest) vals datas arrs acc =
  case BC.words ln of
    [] -> parseLines rest vals datas arrs acc
    (w : _) | "#" `BS.isPrefixOf` w -> parseLines rest vals datas arrs acc
    ("DEFVAL" : sid : spec : []) -> do
      vid <- parseInt sid
      v <- parseEntries spec
      parseLines rest (IntMap.insert vid (force v) vals) datas arrs acc
    ("DEFVAL_GEN" : sid : snp : snt : sne : []) -> do
      vid <- parseInt sid
      np <- parseInt snp
      nt <- parseInt snt
      ne <- parseInt sne
      parseLines rest (IntMap.insert vid (force (gridEntries np nt ne)) vals) datas arrs acc
    ("DEFDATA" : sid : toks) -> do
      did <- parseInt sid
      (d, leftover) <- parseData toks
      if null leftover
        then parseLines rest vals (IntMap.insert did (force d) datas) arrs acc
        else Left ("trailing DEFDATA tokens for id " <> show sid)
    ("DEFARR" : sid : spec : []) -> do
      aid <- parseInt sid
      items <- parseHexList spec
      let !vec = Vector.fromList items
      parseLines rest vals datas (IntMap.insert aid vec arrs) acc
    ("OP" : kind : args) -> do
      op <- parseOp vals datas arrs kind args
      parseLines rest vals datas arrs (op : acc)
    _ -> Left ("unrecognised line: " <> show (BS.take 80 ln))

parseOp
  :: IntMap Entries
  -> IntMap Data
  -> IntMap (Vector ByteString)
  -> ByteString
  -> [ByteString]
  -> Either String ParsedOp
parseOp vals datas arrs kind args = case (kind, args) of
  ("insertCoin", [sv, sc, st, sq]) ->
    PlainOp <$> (OpInsertCoin <$> getVal sv <*> decodeHex sc <*> decodeHex st <*> parseInteger sq)
  ("unionValue", [sa, sb]) ->
    PlainOp <$> (OpUnionValue <$> getVal sa <*> getVal sb)
  ("unValueData", [sd]) ->
    PlainOp <$> (OpUnValueData <$> getData sd)
  ("scaleValue", [ss, sv]) ->
    PlainOp <$> (OpScaleValue <$> parseInteger ss <*> getVal sv)
  ("keepPolicies", [sv, sps]) ->
    PlainOp <$> (flip OpKeepPolicies <$> getVal sv <*> parseHexList sps)
  ("dropPolicies", [sv, sps]) ->
    PlainOp <$> (flip OpDropPolicies <$> getVal sv <*> parseHexList sps)
  ("policies", [sv]) ->
    PlainOp <$> (OpPolicies <$> getVal sv)
  ("assetCount", [sv]) ->
    PlainOp <$> (OpAssetCount <$> getVal sv)
  ("lookupCoin", [sv, sc, st]) -> do
    v <- getVal sv
    c <- decodeHex sc
    t <- decodeHex st
    pure (PlainOp (OpLookupCoin c t v))
  ("valueContains", [sa, sb]) ->
    PlainOp <$> (OpValueContains <$> getVal sa <*> getVal sb)
  ("valueData", [sv]) ->
    PlainOp <$> (OpValueData <$> getVal sv)
  ("multiIndexArray", [sa, sis]) ->
    PlainOp <$> (OpMultiIndexArray <$> getArr sa <*> parseIntList sis)
  ("multiIndexArrayScattered", [sa, sis]) ->
    ScatteredArrayOp <$> getArr sa <*> parseIntList sis
  ("accessors", [sv]) ->
    PlainOp <$> (OpAccessors <$> getVal sv)
  ("valueDataBoundary", [sn]) ->
    PlainOp <$> (OpValueData . sizedEntries <$> parseInt sn)
  ("chainNegFilter", [sv, sc, st, sq, sp]) ->
    PlainOp <$> (OpChainNegFilter <$> getVal sv <*> decodeHex sc <*> decodeHex st <*> parseInteger sq <*> decodeHex sp)
  _ -> Left ("invalid OP " <> show kind <> " args=" <> show args)
  where
    getVal s = do
      i <- parseInt s
      maybe (Left ("unknown DEFVAL id " <> show s)) Right (IntMap.lookup i vals)
    getData s = do
      i <- parseInt s
      maybe (Left ("unknown DEFDATA id " <> show s)) Right (IntMap.lookup i datas)
    getArr s = do
      i <- parseInt s
      maybe (Left ("unknown DEFARR id " <> show s)) Right (IntMap.lookup i arrs)

parseEntries :: ByteString -> Either String Entries
parseEntries "NONE" = Right Map.empty
parseEntries spec = do
  triples <- mapM parseTriple (BC.split ';' spec)
  let es = nested triples
  if sum (Map.size <$> es) == length triples && all (notElem 0) es
    then Right es
    else Left "DEFVAL with an entry twice, or a zero amount"
  where
    parseTriple entry = case BC.split ':' entry of
      [c, tq] | [t, q] <- BC.split '=' tq -> (,,) <$> decodeHex c <*> decodeHex t <*> parseInteger q
      _ -> Left ("malformed DEFVAL entry: " <> show entry)

parseData :: [ByteString] -> Either String (Data, [ByteString])
parseData [] = Left "unexpected end of DEFDATA"
parseData ("I" : n : rest) = do
  i <- parseInteger n
  Right (I i, rest)
parseData ("B" : h : rest) = do
  bs <- decodeHex h
  Right (B bs, rest)
parseData ("M" : sn : rest) = do
  n <- parseInt sn
  (pairs, rest') <- parsePairs n rest
  Right (Map pairs, rest')
parseData ("L" : sn : rest) = do
  n <- parseInt sn
  (elems, rest') <- parseElems n rest
  Right (List elems, rest')
parseData ("C" : stag : sn : rest) = do
  tag <- parseInteger stag
  n <- parseInt sn
  (elems, rest') <- parseElems n rest
  Right (Constr tag elems, rest')
parseData (tok : _) = Left ("unknown Data tag: " <> show tok)

parsePairs :: Int -> [ByteString] -> Either String ([(Data, Data)], [ByteString])
parsePairs 0 toks = Right ([], toks)
parsePairs n toks = do
  (k', t1) <- parseData toks
  (v', t2) <- parseData t1
  (rest, t3) <- parsePairs (n - 1) t2
  Right ((k', v') : rest, t3)

parseElems :: Int -> [ByteString] -> Either String ([Data], [ByteString])
parseElems 0 toks = Right ([], toks)
parseElems n toks = do
  (x, t1) <- parseData toks
  (xs, t2) <- parseElems (n - 1) t1
  Right (x : xs, t2)

-- | 'NONE' = empty list; '_' = singleton list containing empty ByteString.
parseHexList :: ByteString -> Either String [ByteString]
parseHexList "NONE" = Right []
parseHexList s = mapM decodeHex (BC.split ',' s)

parseIntList :: ByteString -> Either String [Integer]
parseIntList "NONE" = Right []
parseIntList s = mapM parseInteger (BC.split ',' s)

parseInt :: ByteString -> Either String Int
parseInt s = case BC.readInt s of
  Just (x, "") -> Right x
  _ -> Left ("invalid Int: " <> show s)

parseInteger :: ByteString -> Either String Integer
parseInteger s = case BC.readInteger s of
  Just (x, "") -> Right x
  _ -> Left ("invalid Integer: " <> show s)

decodeHex :: ByteString -> Either String ByteString
decodeHex "_" = Right BS.empty
decodeHex s
  | even (BS.length s) && BS.all isHex s =
      Right (fst (BS.unfoldrN (BS.length s `div` 2) (\i -> Just (nib i * 16 + nib (i + 1), i + 2)) 0))
  | otherwise = Left ("invalid hex: " <> show s)
  where
    isHex w = isDigit w || w >= 97 && w <= 102
    isDigit w = w >= 48 && w <= 57
    nib i = let w = BS.index s i in if isDigit w then w - 48 else w - 87
